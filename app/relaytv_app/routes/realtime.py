# SPDX-License-Identifier: GPL-3.0-only
"""Public discovery, SSE, WebSocket, and snapshot-sampler surface for RelayTV realtime."""

from __future__ import annotations

import asyncio
import json as _json
import threading
import time

import anyio

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from .. import state
from ..realtime import (
    HEARTBEAT_SEC,
    OVERLAY_CHANNEL,
    PROTOCOL_VERSION,
    SUBPROTOCOL,
    UI_CHANNEL,
    RealtimeEvent,
    RealtimeSubscriptionClosed,
    realtime_capabilities_payload,
    realtime_hub,
    websocket_origin_allowed,
)
from ._shared import _annotate_queue_items, _routes_seam, logger
from .capabilities import _idle_notifications_enabled_for_player
from .status import _playback_state_fast_snapshot, _status_payload

router = APIRouter()

_ACTIVE_REALTIME_SUBSCRIPTIONS: set[object] = set()
_UI_SAMPLER_TASK: asyncio.Task | None = None
_UI_SAMPLER_STOP: asyncio.Event | None = None
_WS_SEND_TIMEOUT_SEC = 10.0
_MAX_CHANNEL_SUBSCRIBERS = 128


async def _ws_send_json(websocket: WebSocket, payload: dict) -> None:
    await asyncio.wait_for(websocket.send_json(payload), timeout=_WS_SEND_TIMEOUT_SEC)


def _websocket_requested_subprotocols(websocket: WebSocket) -> set[str]:
    raw = str(websocket.headers.get("sec-websocket-protocol") or "")
    return {item.strip() for item in raw.split(",") if item.strip()}


_PENDING_OVERLAY_MAX = 8
_PENDING_OVERLAY_MAX_TTL_SEC = 15.0
_PENDING_OVERLAY: list[tuple[float, dict]] = []
_PENDING_OVERLAY_LOCK = threading.Lock()
_PUSH_OUTCOME = threading.local()


def reset_overlay_push_outcome() -> None:
    _PUSH_OUTCOME.value = ""


def last_overlay_push_outcome() -> str:
    """Outcome of this thread's latest overlay push: delivered, accepted, or unavailable."""
    return str(getattr(_PUSH_OUTCOME, "value", "") or "")


def clear_pending_overlay_events() -> None:
    """Discard toasts waiting for a surface (e.g. notifications were disabled)."""
    with _PENDING_OVERLAY_LOCK:
        _PENDING_OVERLAY.clear()


def _overlay_notifications_enabled() -> bool:
    try:
        return bool(
            _routes_seam(
                "_idle_notifications_enabled_for_player", _idle_notifications_enabled_for_player
            )()
        )
    except Exception:
        return True


def _queue_pending_overlay_event(event: dict) -> bool:
    now = time.monotonic()
    try:
        ttl = float(event.get("duration_ms") or 0) / 1000.0
    except Exception:
        ttl = 0.0
    ttl = min(max(ttl, 1.0), _PENDING_OVERLAY_MAX_TTL_SEC)
    with _PENDING_OVERLAY_LOCK:
        _PENDING_OVERLAY[:] = [(exp, ev) for exp, ev in _PENDING_OVERLAY if exp > now]
        _PENDING_OVERLAY.append((now + ttl, event))
        del _PENDING_OVERLAY[:-_PENDING_OVERLAY_MAX]
    return True


def _take_pending_overlay_events() -> list[dict]:
    now = time.monotonic()
    with _PENDING_OVERLAY_LOCK:
        items = [ev for exp, ev in _PENDING_OVERLAY if exp > now]
        _PENDING_OVERLAY.clear()
    if not items or not _overlay_notifications_enabled():
        return []
    return items


def _replay_pending_overlay_events(subscription: object) -> int:
    """Hand toasts accepted before any subscriber existed to the new subscriber, once."""
    count = 0
    for ev in _take_pending_overlay_events():
        try:
            subscription.schedule(
                RealtimeEvent.create(
                    str(ev.get("type") or "toast"), realtime_hub.current_sequence(OVERLAY_CHANNEL), ev
                )
            )
            count += 1
        except Exception:
            pass
    return count


def _x11_overlay_push(event: dict) -> str:
    """Push a toast/overlay event to connected X11 overlay clients.

    Returns ``delivered`` (published to a subscriber), ``accepted`` (held briefly
    until the surface connects) or ``unavailable`` (notifications disabled).
    """
    if realtime_hub.subscriber_count(OVERLAY_CHANNEL) <= 0:
        if _overlay_notifications_enabled():
            _queue_pending_overlay_event(event)
            outcome = "accepted"
            reason = "toast_pending_no_subscribers"
        else:
            outcome = "unavailable"
            reason = "toast_dropped_no_subscribers"
        _PUSH_OUTCOME.value = outcome
        try:
            if hasattr(state, "update_overlay_delivery_state"):
                state.update_overlay_delivery_state(
                    "disconnected",
                    reason,
                    client_event=str(event.get("type") or "toast"),
                    client_reason=reason,
                )
        except Exception:
            pass
        return outcome
    try:
        if hasattr(state, "update_overlay_delivery_state"):
            state.update_overlay_delivery_state(
                "displaying",
                "toast_pushed",
                client_event=str(event.get("type") or "toast"),
                client_reason="toast_pushed",
            )
    except Exception:
        pass
    realtime_hub.publish(OVERLAY_CHANNEL, str(event.get("type") or "toast"), event)
    _PUSH_OUTCOME.value = "delivered"
    return "delivered"


async def _x11_overlay_sse(request: Request | None = None) -> object:
    """Server-Sent Events stream for X11 overlay."""
    if realtime_hub.subscriber_count(OVERLAY_CHANNEL) >= _MAX_CHANNEL_SUBSCRIBERS:
        return JSONResponse({"detail": "too many realtime subscribers"}, status_code=503)

    async def gen():
        subscription = realtime_hub.subscribe(OVERLAY_CHANNEL, transport="sse", maxsize=50)
        _ACTIVE_REALTIME_SUBSCRIPTIONS.add(subscription)
        try:
            if hasattr(state, "update_overlay_delivery_state"):
                state.update_overlay_delivery_state(
                    "connected",
                    "subscriber_connected",
                    client_event="subscriber",
                    client_reason="subscriber_connected",
                )
        except Exception:
            pass
        try:
            hello = _json.dumps({"type": "hello", "ts": time.time()})
            yield f"data: {hello}\n\n"
            _replay_pending_overlay_events(subscription)
            while True:
                if request is not None and await request.is_disconnected():
                    break
                try:
                    message = await asyncio.wait_for(
                        subscription.get(), timeout=float(HEARTBEAT_SEC)
                    )
                    payload = _json.dumps(message.data, separators=(",", ":"), ensure_ascii=False)
                    yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield f"data: {_json.dumps({'type': 'ping', 'ts': time.time()}, separators=(',', ':'))}\n\n"
                except RealtimeSubscriptionClosed:
                    break
        except asyncio.CancelledError:
            raise
        finally:
            _ACTIVE_REALTIME_SUBSCRIPTIONS.discard(subscription)
            subscription.close()
            try:
                if (
                    hasattr(state, "update_overlay_delivery_state")
                    and realtime_hub.subscriber_count(OVERLAY_CHANNEL) <= 0
                ):
                    state.update_overlay_delivery_state(
                        "disconnected",
                        "subscriber_gone",
                        client_event="subscriber",
                        client_reason="subscriber_gone",
                    )
            except Exception:
                pass

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _x11_overlay_websocket_session(websocket: WebSocket) -> None:
    if SUBPROTOCOL not in _websocket_requested_subprotocols(websocket):
        await websocket.close(code=1002, reason="unsupported realtime protocol")
        return
    if not websocket_origin_allowed(
        origin=websocket.headers.get("origin"),
        host=websocket.headers.get("host"),
        websocket_scheme=str(websocket.scope.get("scheme") or "ws"),
    ):
        await websocket.close(code=1008, reason="origin not allowed")
        return
    if realtime_hub.subscriber_count(OVERLAY_CHANNEL) >= _MAX_CHANNEL_SUBSCRIBERS:
        await websocket.close(code=1013, reason="too many realtime subscribers")
        return

    await websocket.accept(subprotocol=SUBPROTOCOL)
    subscription = realtime_hub.subscribe(
        OVERLAY_CHANNEL,
        transport="websocket",
        maxsize=50,
    )
    _ACTIVE_REALTIME_SUBSCRIPTIONS.add(subscription)
    try:
        if hasattr(state, "update_overlay_delivery_state"):
            state.update_overlay_delivery_state(
                "connected",
                "subscriber_connected",
                client_event="subscriber",
                client_reason="subscriber_connected",
            )
    except Exception:
        pass

    receive_task: asyncio.Task | None = None
    event_task: asyncio.Task | None = None
    initial_snapshot_task: asyncio.Task | None = None

    async def _send_initial_overlay_playback_state() -> None:
        await asyncio.sleep(0.05)
        if subscription.closed:
            return
        fast_fn = _routes_seam("_playback_state_fast_snapshot", _playback_state_fast_snapshot)
        fast = await asyncio.to_thread(fast_fn)
        if subscription.closed:
            return
        snapshot_event = RealtimeEvent.create(
            "playback_state",
            realtime_hub.current_sequence(OVERLAY_CHANNEL),
            _overlay_playback_state_payload(fast),
        )
        subscription.schedule(snapshot_event)

    try:
        hello = RealtimeEvent.create(
            "hello",
            0,
            {
                "protocol_version": PROTOCOL_VERSION,
                "heartbeat_sec": HEARTBEAT_SEC,
                "replay": False,
            },
        )
        await _ws_send_json(websocket, hello.envelope())
        _replay_pending_overlay_events(subscription)
        receive_task = asyncio.create_task(websocket.receive())
        event_task = asyncio.create_task(subscription.get())
        initial_snapshot_task = asyncio.create_task(_send_initial_overlay_playback_state())
        while True:
            done, _pending = await asyncio.wait(
                {receive_task, event_task},
                timeout=float(HEARTBEAT_SEC),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if receive_task in done:
                incoming = receive_task.result()
                if incoming.get("type") == "websocket.disconnect":
                    break
                await websocket.close(code=1008, reason="read-only realtime channel")
                break
            if event_task in done:
                event = event_task.result()
                await _ws_send_json(websocket, event.envelope())
                while True:
                    try:
                        event = subscription.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    await _ws_send_json(websocket, event.envelope())
                event_task = asyncio.create_task(subscription.get())
                continue
            ping = RealtimeEvent.create(
                "ping",
                realtime_hub.current_sequence(OVERLAY_CHANNEL),
                {"type": "ping", "ts": time.time()},
            )
            await _ws_send_json(websocket, ping.envelope())
    except (WebSocketDisconnect, RealtimeSubscriptionClosed, TimeoutError, RuntimeError, OSError):
        pass
    finally:
        _ACTIVE_REALTIME_SUBSCRIPTIONS.discard(subscription)
        subscription.close()
        for task in (receive_task, event_task, initial_snapshot_task):
            if task is not None and not task.done():
                task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(
                *(
                    task
                    for task in (receive_task, event_task, initial_snapshot_task)
                    if task is not None
                ),
                return_exceptions=True,
            )
        try:
            if (
                hasattr(state, "update_overlay_delivery_state")
                and realtime_hub.subscriber_count(OVERLAY_CHANNEL) <= 0
            ):
                state.update_overlay_delivery_state(
                    "disconnected",
                    "subscriber_gone",
                    client_event="subscriber",
                    client_reason="subscriber_gone",
                )
        except Exception:
            pass


def _ui_event_push(event_name: str, event: dict) -> None:
    """Push a lightweight UI event to any connected /ui SSE clients."""
    realtime_hub.publish(UI_CHANNEL, event_name, event)


def _overlay_playback_state_payload(
    fast_snapshot: dict[str, object] | None = None,
) -> dict[str, object]:
    if fast_snapshot is None:
        fast_fn = _routes_seam("_playback_state_fast_snapshot", _playback_state_fast_snapshot)
        snapshot = dict(fast_fn())
    else:
        snapshot = dict(fast_snapshot)
    return {
        "type": "playback_state",
        "state": snapshot,
    }


def _ui_event_push_queue(
    action: str,
    queue: list[object] | None = None,
    queue_length: int | None = None,
    source: str = "api",
) -> None:
    if queue is None:
        with state.QUEUE_LOCK:
            state.ensure_queue_item_ids(state.QUEUE)
            queue = list(state.QUEUE)
    # Supplied snapshots already carry ids assigned at insertion under the
    # queue lock. Publication must never mutate their shared dictionaries.
    queue = _annotate_queue_items(queue)
    qlen = int(queue_length) if queue_length is not None else len(queue)
    push_fn = _routes_seam("_ui_event_push", _ui_event_push)
    push_fn(
        "queue",
        {
            "type": "queue",
            "action": str(action or "").strip() or "refresh",
            "source": str(source or "").strip() or "api",
            "queue_length": qlen,
            "queue": queue,
            "ts": time.time(),
        },
    )


async def _ui_events_sse(request: Request) -> object:
    if realtime_hub.subscriber_count(UI_CHANNEL) >= _MAX_CHANNEL_SUBSCRIBERS:
        return JSONResponse({"detail": "too many realtime subscribers"}, status_code=503)

    async def gen():
        subscription = realtime_hub.subscribe(
            UI_CHANNEL,
            transport="sse",
            maxsize=100,
            replay_latest=True,
        )
        _ACTIVE_REALTIME_SUBSCRIPTIONS.add(subscription)
        last_emit_ts = 0.0

        try:
            hello = _json.dumps(
                {"type": "hello", "ts": time.time()}, separators=(",", ":"), ensure_ascii=False
            )
            yield f"event: hello\ndata: {hello}\n\n"
            last_emit_ts = time.time()

            while True:
                if await request.is_disconnected():
                    break

                try:
                    message = await asyncio.wait_for(subscription.get(), timeout=5.0)
                    payload = _json.dumps(message.data, separators=(",", ":"), ensure_ascii=False)
                    yield f"event: {message.event}\ndata: {payload}\n\n"
                    last_emit_ts = time.time()
                    closed = False
                    while True:
                        try:
                            message = subscription.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        except RealtimeSubscriptionClosed:
                            closed = True
                            break
                        payload = _json.dumps(
                            message.data, separators=(",", ":"), ensure_ascii=False
                        )
                        yield f"event: {message.event}\ndata: {payload}\n\n"
                        last_emit_ts = time.time()
                    if closed:
                        break
                except asyncio.TimeoutError:
                    pass
                except RealtimeSubscriptionClosed:
                    break

                # Idle ping cadence must stay well inside the client's health
                # window (app.js _uiEventHealthy) or a quiet stream reads as dead.
                if (time.time() - last_emit_ts) >= 5.0:
                    ping = _json.dumps(
                        {"type": "ping", "ts": time.time()},
                        separators=(",", ":"),
                        ensure_ascii=False,
                    )
                    yield f"event: ping\ndata: {ping}\n\n"
                    last_emit_ts = time.time()
        finally:
            _ACTIVE_REALTIME_SUBSCRIPTIONS.discard(subscription)
            subscription.close()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


_SNAPSHOT_VOLATILE_KEYS = frozenset(
    {
        "ts",
        "playback_runtime_time_in_state_sec",
        "jellyfin_last_sync_age_sec",
        "native_qt_telemetry_age_sec",
        "native_qt_overlay_renderer_rss_mb",
        "qt_shell_supervisor_last_check_ts",
        "qt_shell_display_boot_grace_remaining_sec",
    }
)


def _snapshot_dedupe_json(
    payload: dict[str, object],
    *,
    ignore_keys: frozenset[str] = _SNAPSHOT_VOLATILE_KEYS,
) -> str:
    filtered = {key: value for key, value in payload.items() if key not in ignore_keys}
    return _json.dumps(
        filtered,
        separators=(",", ":"),
        ensure_ascii=False,
        sort_keys=True,
    )


async def _ui_snapshot_sampler(stop_event: asyncio.Event) -> None:
    last_fast_json = ""
    last_overlay_fast_json = ""
    last_status_json = ""
    last_has_now_playing = None
    last_queue_length = None
    last_full_ts = 0.0

    async def _wait(delay: float) -> None:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    while not stop_event.is_set():
        ui_subscribers = realtime_hub.subscriber_count(UI_CHANNEL)
        overlay_subscribers = realtime_hub.subscriber_count(OVERLAY_CHANNEL)
        if ui_subscribers <= 0 and overlay_subscribers <= 0:
            last_fast_json = ""
            last_overlay_fast_json = ""
            last_status_json = ""
            last_has_now_playing = None
            last_queue_length = None
            last_full_ts = 0.0
            await _wait(0.25)
            continue

        try:
            now_ts = time.monotonic()
            fast_fn = _routes_seam("_playback_state_fast_snapshot", _playback_state_fast_snapshot)
            fast = await asyncio.to_thread(fast_fn)
            fast_json = _snapshot_dedupe_json(fast)
            queue_length = int(fast.get("queue_length") or 0)
            has_now_playing = bool(fast.get("has_now_playing"))
            force_full = ui_subscribers > 0 and (
                last_queue_length is None
                or queue_length != last_queue_length
                or has_now_playing != last_has_now_playing
                or (now_ts - last_full_ts) >= 5.0
            )

            if ui_subscribers > 0:
                if fast_json != last_fast_json:
                    last_fast_json = fast_json
                    realtime_hub.publish(UI_CHANNEL, "playback", fast)
            else:
                last_fast_json = ""

            if overlay_subscribers > 0:
                if not last_overlay_fast_json:
                    await _wait(0.05)
                    if not stop_event.is_set() and realtime_hub.subscriber_count(OVERLAY_CHANNEL) > 0:
                        fast = await asyncio.to_thread(fast_fn)
                        fast_json = _snapshot_dedupe_json(fast)
                        last_overlay_fast_json = fast_json
                        realtime_hub.publish(
                            OVERLAY_CHANNEL,
                            "playback_state",
                            _overlay_playback_state_payload(fast),
                        )
                elif fast_json != last_overlay_fast_json:
                    last_overlay_fast_json = fast_json
                    realtime_hub.publish(
                        OVERLAY_CHANNEL,
                        "playback_state",
                        _overlay_playback_state_payload(fast),
                    )
            else:
                last_overlay_fast_json = ""

            if force_full:
                status_fn = _routes_seam("_status_payload", _status_payload)
                full = await asyncio.to_thread(status_fn)
                full_json = _snapshot_dedupe_json(full)
                if full_json != last_status_json:
                    last_status_json = full_json
                    realtime_hub.publish(UI_CHANNEL, "status", full)
                last_full_ts = time.monotonic()
                last_queue_length = queue_length
                last_has_now_playing = has_now_playing
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("ui_snapshot_sampler_failed", exc_info=True)
        await _wait(0.75)


async def start_realtime_runtime() -> None:
    global _UI_SAMPLER_STOP, _UI_SAMPLER_TASK
    if _UI_SAMPLER_TASK is not None and not _UI_SAMPLER_TASK.done():
        return
    _UI_SAMPLER_STOP = asyncio.Event()
    sampler_fn = _routes_seam("_ui_snapshot_sampler", _ui_snapshot_sampler)
    _UI_SAMPLER_TASK = asyncio.create_task(
        sampler_fn(_UI_SAMPLER_STOP),
        name="relaytv-ui-snapshot-sampler",
    )


async def stop_realtime_runtime() -> None:
    global _UI_SAMPLER_STOP, _UI_SAMPLER_TASK
    task = _UI_SAMPLER_TASK
    stop_event = _UI_SAMPLER_STOP
    _UI_SAMPLER_TASK = None
    _UI_SAMPLER_STOP = None
    if stop_event is not None:
        stop_event.set()
    try:
        realtime_hub.close_all()
    except Exception:
        pass
    active = list(_ACTIVE_REALTIME_SUBSCRIPTIONS)
    _ACTIVE_REALTIME_SUBSCRIPTIONS.clear()
    for subscription in active:
        try:
            subscription.close()
        except Exception:
            pass
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


async def _ui_websocket_session(websocket: WebSocket) -> None:
    if SUBPROTOCOL not in _websocket_requested_subprotocols(websocket):
        await websocket.close(code=1002, reason="unsupported realtime protocol")
        return
    if not websocket_origin_allowed(
        origin=websocket.headers.get("origin"),
        host=websocket.headers.get("host"),
        websocket_scheme=str(websocket.scope.get("scheme") or "ws"),
    ):
        await websocket.close(code=1008, reason="origin not allowed")
        return
    if realtime_hub.subscriber_count(UI_CHANNEL) >= _MAX_CHANNEL_SUBSCRIBERS:
        await websocket.close(code=1013, reason="too many realtime subscribers")
        return

    await websocket.accept(subprotocol=SUBPROTOCOL)
    subscription = realtime_hub.subscribe(
        UI_CHANNEL,
        transport="websocket",
        maxsize=100,
        replay_latest=True,
    )
    _ACTIVE_REALTIME_SUBSCRIPTIONS.add(subscription)
    receive_task: asyncio.Task | None = None
    event_task: asyncio.Task | None = None

    try:
        hello = RealtimeEvent.create(
            "hello",
            0,
            {
                "protocol_version": PROTOCOL_VERSION,
                "heartbeat_sec": HEARTBEAT_SEC,
                "replay": False,
            },
        )
        await _ws_send_json(websocket, hello.envelope())
        receive_task = asyncio.create_task(websocket.receive())
        event_task = asyncio.create_task(subscription.get())

        while True:
            done, _pending = await asyncio.wait(
                {receive_task, event_task},
                timeout=float(HEARTBEAT_SEC),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if receive_task in done:
                incoming = receive_task.result()
                if incoming.get("type") == "websocket.disconnect":
                    break
                await websocket.close(code=1008, reason="read-only realtime channel")
                break
            if event_task in done:
                event = event_task.result()
                await _ws_send_json(websocket, event.envelope())
                while True:
                    try:
                        event = subscription.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    await _ws_send_json(websocket, event.envelope())
                event_task = asyncio.create_task(subscription.get())
                continue

            ping = RealtimeEvent.create(
                "ping",
                realtime_hub.current_sequence(UI_CHANNEL),
                {"type": "ping", "ts": time.time()},
            )
            await _ws_send_json(websocket, ping.envelope())
    except (WebSocketDisconnect, RealtimeSubscriptionClosed, TimeoutError, RuntimeError, OSError):
        pass
    finally:
        _ACTIVE_REALTIME_SUBSCRIPTIONS.discard(subscription)
        subscription.close()
        for task in (receive_task, event_task):
            if task is not None and not task.done():
                task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(
                *(task for task in (receive_task, event_task) if task is not None),
                return_exceptions=True,
            )


@router.get("/realtime/capabilities")
def realtime_capabilities() -> JSONResponse:
    return JSONResponse(
        realtime_capabilities_payload(websocket_enabled=True),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/ui/events")
async def ui_events(request: Request):
    return await _routes_seam("_ui_events_sse", _ui_events_sse)(request)


@router.websocket("/ui/ws")
async def ui_websocket(websocket: WebSocket) -> None:
    await _routes_seam("_ui_websocket_session", _ui_websocket_session)(websocket)


@router.websocket("/x11/overlay/ws")
async def x11_overlay_websocket(websocket: WebSocket) -> None:
    await _routes_seam("_x11_overlay_websocket_session", _x11_overlay_websocket_session)(websocket)
