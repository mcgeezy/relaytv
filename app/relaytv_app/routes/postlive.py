# SPDX-License-Identifier: GPL-3.0-only
"""Serve post-live relay sessions to mpv as progressive matroska.

Loopback-internal: the player hands mpv a ``/postlive/{token}.mkv`` URL
after :mod:`relaytv_app.postlive_relay` spawns the yt-dlp → ffmpeg
pipeline behind it. Tokens are single-use capabilities minted per
session; the route is a read (GET), so the optional ``RELAYTV_API_TOKEN``
write guard never applies — mpv sends no credentials, by design.
"""

import asyncio
import threading

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .. import postlive_relay

router = APIRouter()

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}
_STREAM_PREFETCH_CHUNKS = 4
_SENTINEL = object()


def _require_loopback_client(request: Request) -> None:
    host = str(getattr(request.client, "host", "") or "").strip().lower()
    if host in _LOOPBACK_HOSTS:
        return
    if host == "testclient" and getattr(request.app.state, "testing", False):
        return
    raise HTTPException(status_code=403, detail="Post-live relay stream is local-only")


async def _offload_postlive_stream(token: str, stream):
    """Drive ``postlive_relay.aiter_stream`` on a worker thread so sync spool reads never block the event loop."""
    main_loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, object]] = asyncio.Queue()
    state_lock = threading.Lock()
    bridge: dict[str, object] = {
        "worker_loop": None,
        "credits": None,
        "task": None,
        "cancelled": False,
        "entered": False,
    }

    def _enqueue(kind: str, payload: object) -> None:
        try:
            main_loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))
        except RuntimeError:
            pass

    def _worker() -> None:
        worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(worker_loop)
        credits = asyncio.Semaphore(_STREAM_PREFETCH_CHUNKS)

        async def _consume() -> None:
            try:
                while True:
                    bridge["entered"] = True
                    chunk = await stream.__anext__()
                    await credits.acquire()
                    _enqueue("data", chunk)
            except StopAsyncIteration:
                _enqueue("eof", _SENTINEL)
            except asyncio.CancelledError:
                try:
                    await stream.aclose()
                except Exception:
                    pass
                raise
            except BaseException as exc:
                _enqueue("error", exc)

        async def _runner() -> None:
            with state_lock:
                if bridge["cancelled"]:
                    already_cancelled = True
                    task = None
                else:
                    already_cancelled = False
                    task = worker_loop.create_task(_consume())
                    bridge["worker_loop"] = worker_loop
                    bridge["credits"] = credits
                    bridge["task"] = task
            if already_cancelled:
                try:
                    await stream.aclose()
                except Exception:
                    pass
                postlive_relay.close_session(token, reason="reader disconnected")
                return
            assert task is not None
            try:
                await task
            except asyncio.CancelledError:
                if not bridge["entered"]:
                    try:
                        await stream.aclose()
                    except Exception:
                        pass
                    postlive_relay.close_session(token, reason="reader disconnected")
            finally:
                with state_lock:
                    bridge["worker_loop"] = None
                    bridge["credits"] = None
                    bridge["task"] = None

        try:
            worker_loop.run_until_complete(_runner())
        finally:
            try:
                worker_loop.run_until_complete(worker_loop.shutdown_asyncgens())
            except Exception:
                pass
            worker_loop.close()

    thread = threading.Thread(target=_worker, name="relaytv-postlive-stream", daemon=True)
    thread.start()

    try:
        while True:
            kind, payload = await queue.get()
            if kind == "data":
                with state_lock:
                    wloop = bridge["worker_loop"]
                    credits = bridge["credits"]
                    if wloop is not None and credits is not None:
                        try:
                            wloop.call_soon_threadsafe(credits.release)
                        except RuntimeError:
                            pass
                yield payload
            elif kind == "eof":
                return
            elif kind == "error":
                raise payload  # type: ignore[misc]
    finally:
        with state_lock:
            bridge["cancelled"] = True
            wloop = bridge["worker_loop"]
            task = bridge["task"]
            if wloop is not None and task is not None:
                try:
                    wloop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    pass


@router.get("/postlive/{token}.mkv")
async def postlive_stream(token: str, request: Request):
    _require_loopback_client(request)
    stream = postlive_relay.aiter_stream(token)
    if stream is None:
        # Unknown token, closed session, or a reconnect: the relay is
        # progressive-only, so a stream can only ever be served once.
        return JSONResponse({"detail": "no such relay session"}, status_code=404)
    return StreamingResponse(
        _offload_postlive_stream(token, stream),
        media_type="video/x-matroska",
    )
