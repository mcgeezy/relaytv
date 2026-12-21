# SPDX-License-Identifier: GPL-3.0-only
import contextvars
import os
import tempfile
import time
import uuid

import anyio
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool

from .. import playback_service, public_media, state, upload_store
from ..debug import get_logger
from ._shared import (
    _routes_seam,
    _smart_item_from_url as _shared_smart_item_from_url,
    _tv_locale_settings as _shared_tv_locale_settings,
)
from .overlay import (
    _playback_notification_display_sec as _overlay_playback_notification_display_sec,
    _push_overlay_toast as _overlay_push_overlay_toast,
    _push_queue_added_toast_async as _overlay_push_queue_added_toast_async,
)
from .realtime import _ui_event_push_queue as _realtime_ui_event_push_queue


_ADMITTED_UPLOAD_SLOT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_ADMITTED_UPLOAD_SLOT", default=None
)


def _parse_content_length(request: object) -> int | None:
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    raw = str(headers.get("content-length") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    if value < 0:
        raise HTTPException(status_code=400, detail="Invalid Content-Length header")
    return value


async def _admit_upload_request(request: object, settings_snapshot: dict | None = None) -> str:
    """Enforce pre-spool Content-Length, concurrency cap, aggregate quota, and disk floor."""
    snapshot = (
        settings_snapshot
        if isinstance(settings_snapshot, dict)
        else (state.get_settings() if hasattr(state, "get_settings") else {})
    )
    max_bytes = upload_store.max_upload_bytes(snapshot)
    content_length = _parse_content_length(request)
    overhead = upload_store.multipart_overhead_bytes()
    if content_length is not None and content_length > (max_bytes + overhead):
        raise HTTPException(
            status_code=413,
            detail="Uploaded media exceeds configured storage size limit",
        )
    expected_bytes = min(content_length, max_bytes) if content_length is not None else 0
    slot_id = f"slot_{uuid.uuid4().hex[:16]}"
    for attempt in range(2):
        free_bytes = await run_in_threadpool(upload_store.free_disk_bytes)
        try:
            upload_store.reserve_upload_slot(
                slot_id,
                expected_bytes=expected_bytes,
                max_bytes=max_bytes,
                free_bytes=free_bytes,
            )
            break
        except HTTPException as exc:
            if exc.status_code != 507 or attempt:
                raise
            # Expired files can keep us below the disk floor indefinitely if
            # admission never reaches the handler's routine cleanup.
            await run_in_threadpool(upload_store.cleanup_uploads, snapshot)
    return slot_id


class _UploadPrecheckRoute(APIRoute):
    """Run upload admission checks before FastAPI parses and spools multipart bodies."""

    def get_route_handler(self):
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(request: Request):
            if request.method != "POST":
                return await original_route_handler(request)
            slot_id = await _admit_upload_request(request)
            token = _ADMITTED_UPLOAD_SLOT.set(slot_id)
            try:
                return await original_route_handler(request)
            finally:
                _ADMITTED_UPLOAD_SLOT.reset(token)
                upload_store.release_upload_slot(slot_id)

        return custom_route_handler


router = APIRouter(route_class=_UploadPrecheckRoute)
logger = get_logger("routes.uploads")

# Ingestion runs on the event loop, so every blocking call here stalls HTTP
# controls and realtime subscribers for the whole upload. The writes, syncs,
# metadata, and cleanup scans all move to a worker thread.
#
# The per-chunk fsync went further than durability needed: a 4 GiB upload
# issued roughly 4000 fsyncs *and* 4000 JSON session rewrites, each one a
# write plus an os.replace. Durable progress is batched instead. The in-memory
# session stays exact — it drives the progressive-start decision — and the
# session file is still written immediately on every state change (progressive
# start, fallback, completion), so restart behavior is unchanged; only the
# routine progress heartbeat is coarser.
_DURABLE_SYNC_BYTES = 64 * 1024 * 1024
_DURABLE_SYNC_SEC = 5.0
_PRE_REGISTERED_UPLOAD_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_PRE_REGISTERED_UPLOAD_ID", default=None
)


def _open_temp_upload_file(target_dir: str) -> tuple[object, str]:
    """Create and open an exclusive upload temp file off the event loop."""
    fd, tmp_path = tempfile.mkstemp("relaytv-upload-", ".part", target_dir)
    try:
        return os.fdopen(fd, "wb"), tmp_path
    except Exception:
        os.close(fd)
        raise


def _open_binary_write(path: str):
    """Open an upload destination file for writing off the event loop."""
    return open(path, "wb")


def _close_file_handle(handle: object | None) -> None:
    """Close an open upload file handle off the event loop."""
    if handle is None:
        return
    handle.close()


def _write_chunk(handle, chunk: bytes, *, sync: bool) -> None:
    """Blocking file write, run off the event loop."""
    handle.write(chunk)
    if sync:
        handle.flush()
        os.fsync(handle.fileno())


def _cleanup_tmp_file(path: str) -> None:
    """Remove an incomplete upload temp file off the event loop."""
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


@router.get("/media/uploads/{upload_id}/{filename}", name="get_uploaded_media")
def get_uploaded_media(upload_id: str, filename: str):
    meta = upload_store.load_metadata(upload_id)
    if not isinstance(meta, dict):
        raise HTTPException(status_code=410, detail="Uploaded media expired or removed")
    expected_name = os.path.basename(
        str(meta.get("public_name") or meta.get("filename") or "").strip()
    )
    if os.path.basename(filename) != expected_name:
        raise HTTPException(status_code=404, detail="Uploaded media not found")
    path = upload_store.stored_file_path(meta)
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=410, detail="Uploaded media expired or removed")
    media_type = upload_store.canonical_upload_mime_type(
        meta.get("mime_type"), expected_name
    )
    return FileResponse(
        path,
        media_type=media_type,
        filename=str(meta.get("filename") or expected_name),
        headers={
            "Cache-Control": "private, max-age=60",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _playback_notification_display_sec() -> float:
    return _routes_seam(
        "_playback_notification_display_sec", _overlay_playback_notification_display_sec
    )()


def _push_overlay_toast(**kwargs) -> None:
    _routes_seam("_push_overlay_toast", _overlay_push_overlay_toast)(**kwargs)


def _smart_item_from_url(url: str, *, lightweight: bool = False) -> dict:
    smart_item_from_url = _routes_seam("_smart_item_from_url", _shared_smart_item_from_url)
    if lightweight:
        return smart_item_from_url(url, lightweight=True)
    return smart_item_from_url(url)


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


def _uploaded_media_title(title: str | None, filename: str, public_name: str) -> str:
    return str(title or "").strip() or os.path.basename(filename or public_name) or public_name


def _uploaded_media_meta(
    upload_id: str,
    *,
    filename: str,
    public_name: str,
    title: str,
    content_type: str,
    size_bytes: int = 0,
) -> dict:
    canonical_mime = upload_store.canonical_upload_mime_type(content_type, public_name)
    return {
        "id": upload_id,
        "filename": os.path.basename(filename or public_name),
        "public_name": public_name,
        "stored_name": public_name,
        "title": title,
        "mime_type": canonical_mime,
        "size_bytes": int(size_bytes),
        "created_unix": float(time.time()),
    }


def _progressive_fallback_toast() -> None:
    try:
        from .. import i18n

        tv_locale_fn = _routes_seam("_tv_locale_settings", _shared_tv_locale_settings)
        _push_overlay_toast(
            text=i18n.tv_t(
                "tv.toast.upload_waiting_full_file",
                settings_payload=tv_locale_fn(),
            ),
            duration=_playback_notification_display_sec(),
            level="warn",
            icon="clock",
        )
    except Exception:
        pass


async def _play_uploaded_item(item: dict, *, mode: str) -> dict:
    return await run_in_threadpool(playback_service.play_now, item, False, False, False, mode)


def _enqueue_uploaded_media_url(url: str) -> dict:
    try:
        item = _smart_item_from_url(url or "", lightweight=True)
    except TypeError:
        item = _smart_item_from_url(url or "")
    qlen, queue_snapshot = playback_service.queue_item(item)
    try:
        _push_queue_added_toast_async(item, url or "item")
    except Exception:
        pass
    _ui_event_push_queue(
        "add", queue=queue_snapshot, queue_length=qlen, source="ingest_media_enqueue"
    )
    return {
        "status": "queued",
        "item": public_media.public_media_item(upload_store.annotate_item(item)),
        "queue_length": qlen,
        "now_playing": public_media.public_media_item(
            upload_store.annotate_item(state.NOW_PLAYING)
        ),
    }


@router.post("/ingest/media")
async def ingest_media(
    request: Request, file: UploadFile = File(...), title: str | None = Form(None)
):
    settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else {}
    # Scans and stats the whole upload tree; not something to do on the loop.
    await run_in_threadpool(upload_store.cleanup_uploads, settings_snapshot)
    filename = str(getattr(file, "filename", "") or "").strip()
    content_type = str(getattr(file, "content_type", "") or "").split(";", 1)[0].strip().lower()
    if not upload_store.is_allowed_upload(content_type, filename):
        raise HTTPException(
            status_code=400,
            detail="Unsupported media type; upload video/mp4, video/webm, audio/mpeg, or audio/mp4",
        )

    max_bytes = upload_store.max_upload_bytes(settings_snapshot)
    admitted_slot = _ADMITTED_UPLOAD_SLOT.get()
    owns_upload_slot = not admitted_slot
    slot_id = admitted_slot or await _admit_upload_request(request, settings_snapshot)
    pre_registered_id = _PRE_REGISTERED_UPLOAD_ID.get()
    owns_active_upload = not pre_registered_id
    upload_id = pre_registered_id or upload_store.new_upload_id()
    if owns_active_upload:
        upload_store.register_active_upload(upload_id)
    public_name = upload_store.sanitize_upload_filename(filename, content_type=content_type)
    target_dir = upload_store.upload_dir(upload_id)
    out = None
    tmp_path = ""
    size_bytes = 0
    stored_ok = False
    try:
        await run_in_threadpool(os.makedirs, target_dir, 0o777, True)
        out, tmp_path = await run_in_threadpool(_open_temp_upload_file, target_dir)
        final_path = os.path.join(target_dir, public_name)
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size_bytes += len(chunk)
            if size_bytes > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail="Uploaded media exceeds configured storage size limit",
                )
            free_bytes = await run_in_threadpool(upload_store.free_disk_bytes)
            upload_store.record_upload_progress(
                slot_id,
                size_bytes,
                max_bytes=max_bytes,
                free_bytes=free_bytes,
            )
            await run_in_threadpool(_write_chunk, out, chunk, sync=False)
        # One sync at the end: the file is not readable by anything until
        # the os.replace below publishes it.
        await run_in_threadpool(_write_chunk, out, b"", sync=True)
        await run_in_threadpool(_close_file_handle, out)
        out = None
        if size_bytes <= 0:
            raise HTTPException(status_code=400, detail="Uploaded media is empty")
        await run_in_threadpool(os.replace, tmp_path, final_path)
        tmp_path = ""
        media_title = _uploaded_media_title(title, filename, public_name)
        meta = _uploaded_media_meta(
            upload_id,
            filename=filename,
            public_name=public_name,
            title=media_title,
            content_type=content_type,
            size_bytes=size_bytes,
        )
        await run_in_threadpool(upload_store.write_metadata, upload_id, meta)
        media_url = str(
            request.url_for("get_uploaded_media", upload_id=upload_id, filename=public_name)
        )
        cleanup_result = await run_in_threadpool(upload_store.cleanup_uploads, settings_snapshot)
        item = await run_in_threadpool(upload_store.build_item, meta, absolute_url=media_url)
        stored_ok = True
        return {
            "ok": True,
            "media_id": upload_id,
            "media_path": upload_store.upload_public_path(upload_id, public_name),
            "url": media_url,
            "item": item,
            "cleanup": cleanup_result,
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("media_ingest_failed filename=%s error=%s", filename, exc)
        raise HTTPException(status_code=500, detail="Failed storing uploaded media") from exc
    finally:
        try:
            with anyio.CancelScope(shield=True):
                if out is not None:
                    try:
                        await run_in_threadpool(_close_file_handle, out)
                    except Exception:
                        pass
                try:
                    await file.close()
                except Exception:
                    pass
                if tmp_path:
                    await run_in_threadpool(_cleanup_tmp_file, tmp_path)
                if not stored_ok:
                    try:
                        await run_in_threadpool(upload_store.delete_upload, upload_id)
                    except Exception:
                        pass
        finally:
            if owns_active_upload:
                upload_store.unregister_active_upload(upload_id)
            if owns_upload_slot:
                upload_store.release_upload_slot(slot_id)


@router.post("/ingest/media/enqueue")
async def ingest_media_enqueue(
    request: Request, file: UploadFile = File(...), title: str | None = Form(None)
):
    upload_id = upload_store.new_upload_id()
    upload_store.register_active_upload(upload_id)
    token = _PRE_REGISTERED_UPLOAD_ID.set(upload_id)
    try:
        created = await ingest_media(request, file=file, title=title)
        media_url = str(created.get("url") or "").strip() if isinstance(created, dict) else ""
        if not media_url:
            raise HTTPException(status_code=500, detail="Uploaded media missing playback URL")
        result = await run_in_threadpool(_enqueue_uploaded_media_url, media_url)
        out = dict(created)
        out.update({"action": "enqueue", "result": result})
        return out
    finally:
        _PRE_REGISTERED_UPLOAD_ID.reset(token)
        upload_store.unregister_active_upload(upload_id)


@router.post("/ingest/media/play")
async def ingest_media_play(
    request: Request, file: UploadFile = File(...), title: str | None = Form(None)
):
    settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else {}
    # Scans and stats the whole upload tree; not something to do on the loop.
    await run_in_threadpool(upload_store.cleanup_uploads, settings_snapshot)
    filename = str(getattr(file, "filename", "") or "").strip()
    content_type = str(getattr(file, "content_type", "") or "").split(";", 1)[0].strip().lower()
    if not upload_store.is_allowed_upload(content_type, filename):
        raise HTTPException(
            status_code=400,
            detail="Unsupported media type; upload video/mp4, video/webm, audio/mpeg, or audio/mp4",
        )

    max_bytes = upload_store.max_upload_bytes(settings_snapshot)
    admitted_slot = _ADMITTED_UPLOAD_SLOT.get()
    owns_upload_slot = not admitted_slot
    slot_id = admitted_slot or await _admit_upload_request(request, settings_snapshot)
    upload_id = upload_store.new_upload_id()
    public_name = upload_store.sanitize_upload_filename(filename, content_type=content_type)
    media_title = _uploaded_media_title(title, filename, public_name)
    meta = _uploaded_media_meta(
        upload_id,
        filename=filename,
        public_name=public_name,
        title=media_title,
        content_type=content_type,
        size_bytes=0,
    )
    upload_store.register_active_upload(upload_id)
    try:
        await run_in_threadpool(upload_store.write_metadata, upload_id, meta)
        media_url = str(
            request.url_for("get_uploaded_media", upload_id=upload_id, filename=public_name)
        )
        target_dir = upload_store.upload_dir(upload_id)
        await run_in_threadpool(os.makedirs, target_dir, 0o777, True)
        final_path = os.path.join(target_dir, public_name)
        session = upload_store.new_play_session(meta)
        session["path"] = final_path
        await run_in_threadpool(upload_store.write_session, upload_id, session)
    except BaseException:
        # Cancellation or setup failure cannot leave an orphan directory or an
        # id permanently protected from cleanup.
        with anyio.CancelScope(shield=True):
            try:
                await file.close()
            except Exception:
                pass
            try:
                await run_in_threadpool(upload_store.delete_upload, upload_id)
            except Exception:
                pass
        upload_store.unregister_active_upload(upload_id)
        if owns_upload_slot:
            upload_store.release_upload_slot(slot_id)
        raise
    size_bytes = 0
    progressive_started = False
    fallback_reason = ""
    fallback_toast_sent = False
    playback_mode = "full_upload"
    now_playing = None
    stored_ok = False
    synced_bytes = 0
    synced_at = time.monotonic()
    out = None
    try:
        out = await run_in_threadpool(_open_binary_write, final_path)
        while True:
            chunk_started = time.time()
            chunk = await file.read(1024 * 1024)
            chunk_finished = time.time()
            if not chunk:
                break
            size_bytes += len(chunk)
            if size_bytes > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail="Uploaded media exceeds configured storage size limit",
                )
            free_bytes = await run_in_threadpool(upload_store.free_disk_bytes)
            upload_store.record_upload_progress(
                slot_id,
                size_bytes,
                max_bytes=max_bytes,
                free_bytes=free_bytes,
            )
            # Progressive playback reads this file while it is being
            # written, so the bytes must reach the filesystem every chunk.
            # Forcing them all the way to the platter every chunk is what
            # was expensive, and is not what the reader needs.
            now_mono = time.monotonic()
            due = (
                size_bytes - synced_bytes >= _DURABLE_SYNC_BYTES
                or now_mono - synced_at >= _DURABLE_SYNC_SEC
            )
            await run_in_threadpool(_write_chunk, out, chunk, sync=due)

            session = upload_store.mark_session_progress(
                session,
                bytes_received=size_bytes,
                chunk_size=len(chunk),
                chunk_started_unix=chunk_started,
                chunk_finished_unix=chunk_finished,
                path=final_path,
            )
            if due:
                # The in-memory session is exact either way; this is the
                # durable heartbeat, and it rides along with the sync.
                synced_bytes = size_bytes
                synced_at = now_mono
                await run_in_threadpool(upload_store.write_session, upload_id, session)

            if progressive_started or session.get("fallback_to_full_upload") is True:
                continue

            ready, reason = await run_in_threadpool(
                upload_store.progressive_start_ready,
                meta,
                session,
            )
            if ready:
                item = await run_in_threadpool(
                    upload_store.build_item, meta, absolute_url=media_url
                )
                item["_local_stream_path"] = final_path
                try:
                    now_playing = await _play_uploaded_item(item, mode="ingest_media_play")
                    progressive_started = True
                    playback_mode = "progressive"
                    session = upload_store.mark_session_progressive_started(session)
                    await run_in_threadpool(upload_store.write_session, upload_id, session)
                except Exception as exc:
                    logger.warning(
                        "progressive_upload_start_failed id=%s error=%s", upload_id, exc
                    )
                    fallback_reason = "start_failed"
                    session = upload_store.mark_session_fallback(session, fallback_reason)
                    await run_in_threadpool(upload_store.write_session, upload_id, session)
            elif reason not in ("buffering", "warming_up", "waiting_for_upload"):
                fallback_reason = str(reason or "").strip() or "fallback_full_upload"
                session = upload_store.mark_session_fallback(session, fallback_reason)
                await run_in_threadpool(upload_store.write_session, upload_id, session)
                await run_in_threadpool(_progressive_fallback_toast)
                fallback_toast_sent = True

        # Final durable sync: the file is complete and playback may still
        # be reading it.
        await run_in_threadpool(_write_chunk, out, b"", sync=True)
        await run_in_threadpool(_close_file_handle, out)
        out = None

        if size_bytes <= 0:
            raise HTTPException(status_code=400, detail="Uploaded media is empty")

        meta["size_bytes"] = int(size_bytes)
        await run_in_threadpool(upload_store.write_metadata, upload_id, meta)
        session = upload_store.mark_session_complete(session)
        await run_in_threadpool(upload_store.write_session, upload_id, session)

        item = await run_in_threadpool(upload_store.build_item, meta, absolute_url=media_url)
        if not progressive_started:
            if session.get("fallback_to_full_upload") is True and not fallback_toast_sent:
                await run_in_threadpool(_progressive_fallback_toast)
                fallback_toast_sent = True
            item["_local_stream_path"] = final_path
            now_playing = await _play_uploaded_item(item, mode="ingest_media_play")
            playback_mode = "full_upload"
            session = upload_store.mark_session_completed_playback(session, mode=playback_mode)
            await run_in_threadpool(upload_store.write_session, upload_id, session)

        cleanup_result = await run_in_threadpool(upload_store.cleanup_uploads, settings_snapshot)
        final_item = await run_in_threadpool(upload_store.build_item, meta, absolute_url=media_url)
        stored_ok = True
        return {
            "ok": True,
            "media_id": upload_id,
            "media_path": upload_store.upload_public_path(upload_id, public_name),
            "url": media_url,
            "item": final_item,
            "now_playing": public_media.public_media_item(
                upload_store.annotate_item(now_playing)
            ),
            "playback_mode": playback_mode,
            "fallback_reason": fallback_reason,
            "cleanup": cleanup_result,
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("media_ingest_play_failed filename=%s error=%s", filename, exc)
        raise HTTPException(
            status_code=500, detail="Failed storing uploaded media for playback"
        ) from exc
    finally:
        try:
            with anyio.CancelScope(shield=True):
                if out is not None:
                    try:
                        await run_in_threadpool(_close_file_handle, out)
                    except Exception:
                        pass
                try:
                    await file.close()
                except Exception:
                    pass
                if not stored_ok:
                    try:
                        await run_in_threadpool(upload_store.delete_upload, upload_id)
                    except Exception:
                        pass
        finally:
            upload_store.unregister_active_upload(upload_id)
            if owns_upload_slot:
                upload_store.release_upload_slot(slot_id)
