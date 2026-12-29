# SPDX-License-Identifier: GPL-3.0-only
"""Tests for UI static asset delivery, WebSocket channel isolation, and overlay realtime."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import time

from fastapi.testclient import TestClient
import pytest

from relaytv_app import routes, upload_store
from relaytv_app.main import create_app
from relaytv_app.realtime import OVERLAY_CHANNEL, UI_CHANNEL, realtime_hub


@pytest.fixture
def overlay_client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(upload_store, "cleanup_uploads", lambda _settings: None)
    with TestClient(create_app(testing=True)) as client:
        yield client


def test_ui_script_tags_are_all_served_with_http_200(overlay_client: TestClient) -> None:
    ui_res = overlay_client.get("/ui")
    assert ui_res.status_code == 200

    script_srcs = re.findall(r'<script[^>]+src="(/static/ui/[^"]+)"', ui_res.text)
    assert len(script_srcs) >= 6
    api_client_srcs = [src for src in script_srcs if src.startswith("/static/ui/api_client.js")]
    app_srcs = [src for src in script_srcs if src.startswith("/static/ui/app.js")]
    assert len(api_client_srcs) == 1
    assert len(app_srcs) == 1
    assert script_srcs.index(api_client_srcs[0]) < script_srcs.index(app_srcs[0])

    for src in script_srcs:
        asset_res = overlay_client.get(src)
        assert asset_res.status_code == 200, f"{src} returned {asset_res.status_code}"
        assert asset_res.text.strip(), f"{src} returned empty body"
        if src.startswith("/static/ui/api_client.js"):
            assert "RelayTvApi" in asset_res.text


def test_ui_websocket_never_receives_overlay_channel_sequence_or_playback_state(
    overlay_client: TestClient,
) -> None:
    for i in range(500):
        realtime_hub.publish(
            OVERLAY_CHANNEL,
            "playback_state",
            {
                "type": "playback_state",
                "state": {"state": "idle", "playing": False, "seq_marker": i},
            },
        )
    assert realtime_hub.current_sequence(OVERLAY_CHANNEL) >= 500

    received: list[dict] = []
    with overlay_client.websocket_connect(
        "/ui/ws",
        subprotocols=["relaytv.realtime.v1"],
        headers={"origin": "http://testserver"},
    ) as websocket:
        hello = websocket.receive_json()
        received.append(hello)
        assert hello["event"] == "hello"
        assert hello["sequence"] == 0

        # Wait past the 50ms overlay initial snapshot delay to catch any accidental cross-channel leak.
        time.sleep(0.12)

        realtime_hub.publish(UI_CHANNEL, "playback", {"state": "playing", "playing": True})
        for _ in range(5):
            msg = websocket.receive_json()
            received.append(msg)
            if msg["event"] == "playback":
                break
        else:
            pytest.fail(f"Did not receive UI_CHANNEL playback event; got {received}")

    assert all(msg["event"] != "playback_state" for msg in received), received
    non_hello = [msg for msg in received if msg["event"] != "hello"]
    assert all(int(msg.get("sequence") or 0) < 500 for msg in non_hello), non_hello

    node = shutil.which("node")
    assert node is not None, "node is required to validate createSequenceTracker"
    script = (
        "const { createSequenceTracker } = require('./app/relaytv_app/static/ui/realtime_transport.js');\n"
        f"const msgs = {json.dumps(received)};\n"
        "const tracker = createSequenceTracker();\n"
        "const results = msgs.map((m) => ({ event: m.event, seq: m.sequence, ...tracker.accept(m.event, m.sequence, m) }));\n"
        "process.stdout.write(JSON.stringify(results));\n"
    )
    proc = subprocess.run([node, "-e", script], text=True, capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr
    tracked = json.loads(proc.stdout)
    playback_results = [r for r in tracked if r["event"] == "playback"]
    assert len(playback_results) == 1
    assert playback_results[0]["apply"] is True, tracked


def test_overlay_websocket_receives_initial_and_live_playback_state_events(
    overlay_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_state = {"playing": False}

    def fake_snapshot() -> dict[str, object]:
        playing = live_state["playing"]
        return {
            "state": "playing" if playing else "idle",
            "playing": playing,
            "paused": False,
            "idle_dashboard_enabled": True,
            "has_now_playing": playing,
            "queue_length": 0,
        }

    monkeypatch.setattr(routes, "_playback_state_fast_snapshot", fake_snapshot)

    with overlay_client.websocket_connect(
        "/x11/overlay/ws",
        subprotocols=["relaytv.realtime.v1"],
        headers={"origin": "http://testserver"},
    ) as websocket:
        hello = websocket.receive_json()
        assert hello["event"] == "hello"

        # Publish a synchronous toast before initial snapshot finishes: initial playback_state must still arrive.
        realtime_hub.publish(OVERLAY_CHANNEL, "toast", {"type": "toast", "text": "Hello"})
        toast = websocket.receive_json()
        assert toast["event"] == "toast"

        initial = websocket.receive_json()
        assert initial["event"] == "playback_state"
        assert initial["data"]["type"] == "playback_state"
        assert initial["data"]["state"]["state"] == "idle"
        assert initial["data"]["state"]["playing"] is False

        live_state["playing"] = True
        for _ in range(5):
            pushed = websocket.receive_json()
            if (
                pushed["event"] == "playback_state"
                and pushed.get("data", {}).get("state", {}).get("playing") is True
            ):
                break
        else:
            pytest.fail("Did not receive live playing playback_state update from sampler")
        assert pushed["data"]["type"] == "playback_state"
        assert pushed["data"]["state"]["state"] == "playing"


def test_ui_snapshot_sampler_pushes_overlay_playback_state_changes_and_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tick = {"n": 0}
    publish_log: list[tuple[str, str, dict]] = []
    real_publish = realtime_hub.publish

    def spy_publish(channel: str, event: str, data: dict) -> int:
        if channel == OVERLAY_CHANNEL:
            publish_log.append((channel, event, dict(data)))
        return real_publish(channel, event, data)

    monkeypatch.setattr(realtime_hub, "publish", spy_publish)

    def fast_snapshot() -> dict[str, object]:
        tick["n"] += 1
        # Ticks 1-2 attach ("idle"); tick 3 repeats "idle" with new ts (deduped); tick 4 -> "playing".
        playing = tick["n"] >= 4
        return {
            "state": "playing" if playing else "idle",
            "playing": playing,
            "paused": False,
            "has_now_playing": playing,
            "queue_length": 0,
            "ts": 1000 + tick["n"],
        }

    monkeypatch.setattr(routes, "_playback_state_fast_snapshot", fast_snapshot)

    async def scenario() -> None:
        # Step 1: With NO overlay subscriber, sampler must NOT publish to or bump OVERLAY_CHANNEL.
        overlay_seq_before = realtime_hub.current_sequence(OVERLAY_CHANNEL)
        ui_sub = realtime_hub.subscribe(UI_CHANNEL, transport="websocket", maxsize=10)
        stop_ui_only = asyncio.Event()
        ui_task = asyncio.create_task(routes._ui_snapshot_sampler(stop_ui_only))
        try:
            await asyncio.wait_for(ui_sub.get(), timeout=2.0)
            await asyncio.sleep(0.05)
        finally:
            stop_ui_only.set()
            await ui_task
            ui_sub.close()
        assert realtime_hub.current_sequence(OVERLAY_CHANNEL) == overlay_seq_before

        # Step 2: With overlay subscriber attached, sampler pushes initial attach + transitions, deduping noise.
        tick["n"] = 0
        sub = realtime_hub.subscribe(OVERLAY_CHANNEL, transport="websocket", maxsize=10)
        stop_event = asyncio.Event()
        task = asyncio.create_task(routes._ui_snapshot_sampler(stop_event))
        try:
            first = await asyncio.wait_for(sub.get(), timeout=3.0)
            assert first.event == "playback_state"
            assert first.data["state"]["playing"] is False

            second = await asyncio.wait_for(sub.get(), timeout=3.0)
            assert second.event == "playback_state"
            assert second.data["type"] == "playback_state"
            assert second.data["state"]["playing"] is True
        finally:
            stop_event.set()
            await task
            sub.close()

    asyncio.run(scenario())
    assert [entry[2]["state"]["playing"] for entry in publish_log] == [False, True]
    assert all(entry[0] == OVERLAY_CHANNEL and entry[1] == "playback_state" for entry in publish_log)


class _OverlaySseRequest:
    def __init__(self) -> None:
        self.disconnected = False

    async def is_disconnected(self) -> bool:
        return self.disconnected


def test_x11_overlay_sse_pings_at_heartbeat_and_stops_on_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app.routes import realtime as realtime_routes

    assert realtime_routes.HEARTBEAT_SEC == 5
    waits: list[float] = []
    real_wait_for = asyncio.wait_for

    async def _timing_out_wait_for(awaitable, timeout):
        waits.append(timeout)
        return await real_wait_for(awaitable, 0.01)

    async def scenario() -> None:
        request = _OverlaySseRequest()
        response = await routes._x11_overlay_sse(request)
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-accel-buffering"] == "no"
        stream = response.body_iterator
        await anext(stream)
        monkeypatch.setattr(realtime_routes.asyncio, "wait_for", _timing_out_wait_for)
        try:
            assert '"type":"ping"' in await anext(stream)
            assert waits == [5.0]
            request.disconnected = True
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
        finally:
            monkeypatch.undo()
            await stream.aclose()

    asyncio.run(scenario())


def test_x11_overlay_events_route_hands_the_request_to_the_stream(
    overlay_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[object] = []

    async def _fake_sse(request=None):
        seen.append(request)
        return {"ok": True}

    monkeypatch.setattr(routes, "_x11_overlay_sse", _fake_sse)

    assert overlay_client.get("/x11/overlay/events").status_code == 200
    assert seen and seen[0].url.path == "/x11/overlay/events"


def _ws_toast_events(websocket, n: int = 3) -> list[dict]:
    out = []
    for _ in range(n):
        msg = websocket.receive_json()
        if msg["event"] == "toast":
            out.append(msg["data"])
    return out


def _connect_ws(client: TestClient):
    return client.websocket_connect(
        "/x11/overlay/ws",
        subprotocols=["relaytv.realtime.v1"],
        headers={"origin": "http://testserver"},
    )


def test_toast_accepted_before_subscriber_is_delivered_once(
    overlay_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relaytv_app.routes import realtime as rt

    monkeypatch.setattr(rt, "_overlay_notifications_enabled", lambda: True)
    assert rt._x11_overlay_push({"type": "toast", "text": "early", "duration_ms": 5000}) == "accepted"
    with _connect_ws(overlay_client) as ws:
        assert ws.receive_json()["event"] == "hello"
        got = _ws_toast_events(ws, 2)
        assert [e["text"] for e in got] == ["early"]
    with _connect_ws(overlay_client) as ws:
        assert ws.receive_json()["event"] == "hello"
        assert ws.receive_json()["event"] == "playback_state"  # no replayed toast


def test_pending_toasts_are_bounded_expire_and_drop_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app.routes import realtime as rt

    enabled = {"v": True}
    monkeypatch.setattr(rt, "_overlay_notifications_enabled", lambda: enabled["v"])
    for i in range(20):
        rt._x11_overlay_push({"type": "toast", "text": str(i), "duration_ms": 5000})
    assert len(rt._PENDING_OVERLAY) == rt._PENDING_OVERLAY_MAX
    assert rt._PENDING_OVERLAY[-1][1]["text"] == "19"

    clock = {"t": 1000.0}
    monkeypatch.setattr(rt.time, "monotonic", lambda: clock["t"])
    rt.clear_pending_overlay_events()
    rt._x11_overlay_push({"type": "toast", "text": "old", "duration_ms": 2000})
    clock["t"] += 30
    assert rt._take_pending_overlay_events() == []

    rt._x11_overlay_push({"type": "toast", "text": "x", "duration_ms": 2000})
    enabled["v"] = False
    assert rt._take_pending_overlay_events() == []
    assert rt._x11_overlay_push({"type": "toast", "text": "y"}) == "unavailable"
    assert rt._PENDING_OVERLAY == []


def test_startup_toasts_have_distinct_sequences_for_browser_deduplication(
    overlay_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app.routes import realtime as rt

    monkeypatch.setattr(rt, "_overlay_notifications_enabled", lambda: True)
    for text in ("one", "two"):
        assert rt._x11_overlay_push({"type": "toast", "text": text, "duration_ms": 5000}) == "accepted"
    with _connect_ws(overlay_client) as ws:
        assert ws.receive_json()["event"] == "hello"
        first, second = ws.receive_json(), ws.receive_json()
        assert [first["data"]["text"], second["data"]["text"]] == ["one", "two"]
        assert 0 < first["sequence"] < second["sequence"]


def test_delayed_initial_overlay_snapshot_cannot_overwrite_live_event(monkeypatch):
    import threading

    entered, release, done = threading.Event(), threading.Event(), threading.Event()

    def slow_initial():
        entered.set()
        assert release.wait(5)
        return {"playing": False, "state": "idle"}

    to_thread = asyncio.to_thread

    async def observe(fn, *args, **kwargs):
        if fn is slow_initial:
            asyncio.current_task().add_done_callback(lambda task: done.set())
        return await to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(routes, "_playback_state_fast_snapshot", slow_initial)
    monkeypatch.setattr(asyncio, "to_thread", observe)
    # No lifespan sampler. Drive live publication explicitly so no later
    # position sample can repair a stale idle notification.
    client = TestClient(create_app(testing=True))
    with client.websocket_connect(
        "/x11/overlay/ws", subprotocols=["relaytv.realtime.v1"],
        headers={"origin": "http://testserver"},
    ) as websocket:
        assert websocket.receive_json()["event"] == "hello"
        try:
            assert entered.wait(3)
            realtime_hub.publish(OVERLAY_CHANNEL, "playback_state",
                                 {"type": "playback_state", "state": {"playing": True}})
            assert websocket.receive_json()["data"]["state"]["playing"] is True
        finally:
            release.set()
        assert done.wait(3)
        realtime_hub.publish(OVERLAY_CHANNEL, "toast", {"type": "toast", "text": "barrier"})
        assert websocket.receive_json()["event"] == "toast"


def test_overlay_visibility_survives_blocked_websocket_and_toast_overflow(monkeypatch):
    from starlette.websockets import WebSocket
    from relaytv_app.realtime import RealtimeHub
    from relaytv_app.routes import realtime

    hub = RealtimeHub()
    monkeypatch.setattr(realtime, "realtime_hub", hub)
    positions = []

    def sample():
        positions.append(len(positions))
        playing = len(positions) > 1
        return {"playing": playing, "state": "playing" if playing else "idle",
                "position": positions[-1]}

    monkeypatch.setattr(routes, "_playback_state_fast_snapshot", sample)

    async def run():
        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "websocket.connect"})
        idle, blocked, release, stop, drained = (asyncio.Event() for _ in range(5))
        sent = []

        async def send(message):
            if message["type"] != "websocket.send":
                return
            event = json.loads(message["text"])
            sent.append(event)
            if event["event"] == "playback_state":
                idle.set()
            if event["data"].get("text") == "hold":
                blocked.set()
                await release.wait()
            if event["data"].get("text") == "49":
                drained.set()

        ws = WebSocket({
            "type": "websocket", "scheme": "ws", "path": "/x11/overlay/ws",
            "headers": [(b"host", b"testserver"), (b"origin", b"http://testserver"),
                        (b"sec-websocket-protocol", b"relaytv.realtime.v1")],
        }, incoming.get, send)
        tasks = [asyncio.create_task(realtime._x11_overlay_websocket_session(ws))]
        try:
            await asyncio.wait_for(idle.wait(), 2)
            sub, = realtime._ACTIVE_REALTIME_SUBSCRIPTIONS
            hub.publish(OVERLAY_CHANNEL, "toast", {"text": "hold"})
            await asyncio.wait_for(blocked.wait(), 2)
            tasks.append(asyncio.create_task(realtime._ui_snapshot_sampler(stop)))
            async with asyncio.timeout(2):
                while not sub._items:
                    await asyncio.sleep(0.005)
            assert sub._items[0].data["state"]["playing"]
            for n in range(50):
                hub.publish(OVERLAY_CHANNEL, "toast", {"text": str(n)})
            await asyncio.sleep(0)
            assert len(sub._items) == sub.maxsize == 50 and sub.dropped == 1
            release.set()
            await asyncio.wait_for(drained.wait(), 2)
            async with asyncio.timeout(3):
                while len(positions) < 5:
                    await asyncio.sleep(0.01)
        finally:
            release.set()
            stop.set()
            incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(asyncio.gather(*tasks), 2)
        states = [e["data"]["state"]["state"] for e in sent if e["event"] == "playback_state"]
        assert states == ["idle", "playing"]
        assert [e["data"]["text"] for e in sent if e["event"] == "toast"] == [
            "hold", *(str(n) for n in range(1, 50))
        ]
        seq = [e["sequence"] for e in sent if e["event"] != "hello"]
        assert seq == sorted(seq)

    asyncio.run(run())


def test_single_slot_overlay_keeps_latest_visibility_over_toasts():
    from relaytv_app.realtime import RealtimeHub

    async def run():
        hub = RealtimeHub()
        sub = hub.subscribe(OVERLAY_CHANNEL, transport="sse", maxsize=1)
        try:
            hub.publish(OVERLAY_CHANNEL, "playback_state", {"playing": False})
            hub.publish(OVERLAY_CHANNEL, "playback_state", {"playing": True})
            hub.publish(OVERLAY_CHANNEL, "toast", {"text": "lost"})
            await asyncio.sleep(0)
            assert sub.get_nowait().data == {"playing": True}
            assert sub.dropped == 2
            with pytest.raises(asyncio.QueueEmpty):
                sub.get_nowait()
        finally:
            sub.close()

    asyncio.run(run())


@pytest.mark.parametrize("replace", [True, False], ids=["reload", "second-client"])
def test_new_overlay_attachment_revalidates_unchanged_playback(monkeypatch, replace):
    from starlette.websockets import WebSocket
    from relaytv_app.realtime import RealtimeHub
    from relaytv_app.routes import realtime

    hub = RealtimeHub()
    monkeypatch.setattr(realtime, "realtime_hub", hub)
    playing = True
    samples = []

    def sample():
        samples.append(playing)
        return {"playing": playing, "state": "playing" if playing else "idle",
                "position": len(samples)}

    monkeypatch.setattr(routes, "_playback_state_fast_snapshot", sample)

    async def run():
        nonlocal playing
        stop, initial = asyncio.Event(), asyncio.Event()
        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "websocket.connect"})
        delivered = []

        async def send(message):
            if message["type"] == "websocket.send":
                envelope = json.loads(message["text"])
                if envelope["event"] == "playback_state":
                    delivered.append(envelope["data"]["state"])
                    initial.set()

        ws = WebSocket({
            "type": "websocket", "scheme": "ws", "path": "/x11/overlay/ws",
            "headers": [(b"host", b"testserver"), (b"origin", b"http://testserver"),
                        (b"sec-websocket-protocol", b"relaytv.realtime.v1")],
        }, incoming.get, send)
        prior = hub.subscribe(OVERLAY_CHANNEL, transport="websocket", maxsize=50)
        tasks = [asyncio.create_task(realtime._ui_snapshot_sampler(stop))]
        try:
            first = await asyncio.wait_for(prior.get(), 2)
            assert first.data["state"]["playing"]
            # Attach before the sampler wakes again. Only the new socket's
            # initial worker sees idle, so the sampler never sees a transition.
            if replace:
                prior.close()
            playing = False
            tasks.append(asyncio.create_task(realtime._x11_overlay_websocket_session(ws)))
            await asyncio.wait_for(initial.wait(), 2)
            assert delivered[0]["state"] == "idle"
            playing = True
            async with asyncio.timeout(5):
                while len(samples) < 7:
                    await asyncio.sleep(0.01)
            assert not tasks[1].done()
        finally:
            stop.set()
            prior.close()
            incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(asyncio.gather(*tasks), 2)
        assert samples.count(False) == 1
        assert [event["state"] for event in delivered] == ["idle", "playing"]
        # The revalidation uses the settled second sample. Further position
        # changes must not trigger a stream of playback events.
        assert delivered[1]["position"] == delivered[0]["position"] + 2
        assert hub.attachment_generation(OVERLAY_CHANNEL) is None

    asyncio.run(run())
