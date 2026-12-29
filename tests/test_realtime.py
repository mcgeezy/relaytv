# SPDX-License-Identifier: GPL-3.0-only
import asyncio
from pathlib import Path
import re
import threading

from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from relaytv_app import playback_service, player, routes, state, upload_store
from relaytv_app.main import create_app
from relaytv_app.realtime import (
    OVERLAY_CHANNEL,
    UI_CHANNEL,
    RealtimeHub,
    RealtimeEvent,
    RealtimeSubscription,
    RealtimeSubscriptionClosed,
    realtime_capabilities_payload,
    realtime_hub,
    websocket_origin_allowed,
)
from relaytv_app.routes import realtime as realtime_routes


@pytest.fixture
def realtime_client(monkeypatch):
    # Transport tests publish a specific sequence. The live sampler can inject
    # an extra playback event mid-sequence and has its own tests below.
    monkeypatch.setattr(routes, "_ui_snapshot_sampler", lambda stop: stop.wait())
    monkeypatch.setattr(upload_store, "cleanup_uploads", lambda _settings: None)
    with TestClient(create_app(testing=True)) as client:
        yield client


def test_realtime_capabilities_select_only_available_transport() -> None:
    payload = realtime_capabilities_payload(websocket_enabled=False)

    assert payload == {
        "protocol_version": 1,
        "preferred_transport": "sse",
        "websocket": {
            "enabled": False,
            "ui": "/ui/ws",
            "overlay": "/x11/overlay/ws",
            "subprotocol": "relaytv.realtime.v1",
        },
        "sse": {
            "enabled": True,
            "ui": "/ui/events",
            "overlay": "/x11/overlay/events",
        },
        "heartbeat_sec": 5,
        "replay": False,
    }


def test_realtime_capabilities_route_is_open_and_not_cached(monkeypatch) -> None:
    monkeypatch.setenv("RELAYTV_API_TOKEN", "operator-secret")
    client = TestClient(create_app(testing=True))

    response = client.get("/realtime/capabilities")

    assert response.status_code == 200
    assert response.json()["preferred_transport"] == "websocket"
    assert response.headers["cache-control"] == "no-store"
    assert "operator-secret" not in response.text


def test_realtime_event_builds_stable_versioned_envelope() -> None:
    event = RealtimeEvent.create(
        "playback",
        42,
        {"playing": True},
        timestamp=1234.5,
    )

    assert event.envelope() == {
        "version": 1,
        "event": "playback",
        "sequence": 42,
        "timestamp": 1234.5,
        "data": {"playing": True},
    }


@pytest.mark.parametrize("event,sequence", [("", 0), ("   ", 1), ("status", -1)])
def test_realtime_event_rejects_invalid_identity(event: str, sequence: int) -> None:
    with pytest.raises(ValueError):
        RealtimeEvent.create(event, sequence)


@pytest.mark.parametrize(
    ("origin", "host", "scheme"),
    [
        (None, "relaytv.local:8787", "ws"),
        ("", "relaytv.local:8787", "ws"),
        ("http://relaytv.local:8787", "relaytv.local:8787", "ws"),
        ("https://relay.example", "relay.example", "wss"),
        ("https://[2001:db8::1]:8787", "[2001:db8::1]:8787", "wss"),
    ],
)
def test_websocket_origin_accepts_same_origin_and_native_clients(
    origin: str | None,
    host: str,
    scheme: str,
) -> None:
    assert websocket_origin_allowed(origin=origin, host=host, websocket_scheme=scheme)


@pytest.mark.parametrize(
    ("origin", "host", "scheme"),
    [
        ("https://evil.example", "relay.example", "wss"),
        ("http://relay.example", "relay.example", "wss"),
        ("https://relay.example:444", "relay.example", "wss"),
        ("file://relay.example", "relay.example", "wss"),
        ("https://user:pass@relay.example", "relay.example", "wss"),
        ("https://relay.example/path", "relay.example", "wss"),
        ("https://relay.example", "relay.example, evil.example", "wss"),
    ],
)
def test_websocket_origin_rejects_foreign_or_malformed_browser_origins(
    origin: str,
    host: str,
    scheme: str,
) -> None:
    assert not websocket_origin_allowed(origin=origin, host=host, websocket_scheme=scheme)


def test_realtime_hub_hands_thread_publication_to_subscriber_loop() -> None:
    async def scenario() -> None:
        hub = RealtimeHub()
        subscription = hub.subscribe(UI_CHANNEL, transport="sse", maxsize=10)

        scheduled = await asyncio.to_thread(
            hub.publish,
            UI_CHANNEL,
            "queue",
            {"queue_length": 2},
        )
        message = await subscription.get()

        assert scheduled == 1
        assert message.event == "queue"
        assert message.sequence == 1
        assert message.data == {"queue_length": 2}
        subscription.close()

    asyncio.run(scenario())


def test_realtime_hub_copies_payload_before_late_delivery() -> None:
    async def scenario() -> None:
        hub = RealtimeHub()
        subscription = hub.subscribe(UI_CHANNEL, transport="websocket", maxsize=10)
        payload = {"queue": [{"title": "Original"}]}

        hub.publish(UI_CHANNEL, "queue", payload)
        payload["queue"][0]["title"] = "Mutated"
        message = await subscription.get()

        assert message.data == {"queue": [{"title": "Original"}]}
        subscription.close()

    asyncio.run(scenario())


def test_realtime_hub_coalesces_snapshots_without_reordering_other_events() -> None:
    async def scenario() -> None:
        hub = RealtimeHub()
        subscription = hub.subscribe(UI_CHANNEL, transport="websocket", maxsize=10)

        hub.publish(UI_CHANNEL, "playback", {"position": 1})
        hub.publish(UI_CHANNEL, "queue", {"queue_length": 2})
        hub.publish(UI_CHANNEL, "playback", {"position": 3})
        await asyncio.sleep(0)

        queue_message = subscription.get_nowait()
        playback_message = subscription.get_nowait()
        assert (queue_message.sequence, queue_message.event) == (2, "queue")
        assert queue_message.data == {"queue_length": 2}
        assert (playback_message.sequence, playback_message.event) == (3, "playback")
        assert playback_message.data == {"position": 3}
        with pytest.raises(asyncio.QueueEmpty):
            subscription.get_nowait()
        assert subscription.coalesced == 1
        subscription.close()

    asyncio.run(scenario())


def test_realtime_hub_serializes_cross_thread_sequence_handoff() -> None:
    async def scenario() -> None:
        hub = RealtimeHub()
        subscription = hub.subscribe(UI_CHANNEL, transport="websocket", maxsize=10)
        original_schedule = subscription.schedule
        first_waiting = threading.Event()
        release_first = threading.Event()
        second_scheduled = threading.Event()

        def controlled_schedule(event: RealtimeEvent) -> bool:
            if event.sequence == 1:
                first_waiting.set()
                assert release_first.wait(timeout=2)
            elif event.sequence == 2:
                second_scheduled.set()
            return original_schedule(event)

        subscription.schedule = controlled_schedule  # type: ignore[method-assign]
        first = asyncio.create_task(
            asyncio.to_thread(hub.publish, UI_CHANNEL, "queue", {"value": 1})
        )
        assert await asyncio.to_thread(first_waiting.wait, 2)
        second = asyncio.create_task(
            asyncio.to_thread(hub.publish, UI_CHANNEL, "jellyfin", {"value": 2})
        )

        # Under the ordering lock, the second publisher cannot hand off its
        # event while the first handoff is paused.
        assert not await asyncio.to_thread(second_scheduled.wait, 0.1)
        release_first.set()
        await asyncio.gather(first, second)
        await asyncio.sleep(0)

        messages = [subscription.get_nowait(), subscription.get_nowait()]
        assert [(item.sequence, item.event) for item in messages] == [
            (1, "queue"),
            (2, "jellyfin"),
        ]
        subscription.close()

    asyncio.run(scenario())


def test_realtime_hub_schedules_replay_before_concurrent_publication(monkeypatch) -> None:
    async def scenario() -> None:
        hub = RealtimeHub()
        keeper = hub.subscribe(UI_CHANNEL, transport="sse", maxsize=10)
        hub.publish(UI_CHANNEL, "playback", {"position": 1})
        await asyncio.sleep(0)

        original_schedule = RealtimeSubscription.schedule
        replay_waiting = threading.Event()
        release_replay = threading.Event()

        def controlled_schedule(self, event: RealtimeEvent) -> bool:
            if self is not keeper and event.sequence == 1:
                replay_waiting.set()
                timer = threading.Timer(0.2, release_replay.set)
                timer.start()
                try:
                    assert release_replay.wait(timeout=2)
                finally:
                    timer.cancel()
            return original_schedule(self, event)

        monkeypatch.setattr(RealtimeSubscription, "schedule", controlled_schedule)

        def publish_after_replay_starts() -> None:
            assert replay_waiting.wait(timeout=2)
            hub.publish(UI_CHANNEL, "queue", {"queue_length": 2})

        publisher = threading.Thread(target=publish_after_replay_starts)
        publisher.start()
        replayed = hub.subscribe(
            UI_CHANNEL,
            transport="websocket",
            maxsize=10,
            replay_latest=True,
        )
        publisher.join(timeout=2)
        assert not publisher.is_alive()
        await asyncio.sleep(0)

        messages = [replayed.get_nowait(), replayed.get_nowait()]
        assert [(item.sequence, item.event) for item in messages] == [
            (1, "playback"),
            (2, "queue"),
        ]
        keeper.close()
        replayed.close()

    asyncio.run(scenario())


def test_realtime_hub_drops_oldest_non_snapshot_when_bounded() -> None:
    async def scenario() -> None:
        hub = RealtimeHub()
        subscription = hub.subscribe(OVERLAY_CHANNEL, transport="sse", maxsize=2)

        for number in range(3):
            hub.publish(OVERLAY_CHANNEL, "toast", {"number": number})
        await asyncio.sleep(0)

        assert subscription.get_nowait().data == {"number": 1}
        assert subscription.get_nowait().data == {"number": 2}
        assert subscription.dropped == 1
        subscription.close()

    asyncio.run(scenario())


def test_realtime_hub_tracks_transport_counts_and_closes_waiters() -> None:
    async def scenario() -> None:
        hub = RealtimeHub()
        ui = hub.subscribe(UI_CHANNEL, transport="sse", maxsize=2)
        overlay = hub.subscribe(OVERLAY_CHANNEL, transport="websocket", maxsize=2)

        assert hub.subscriber_count(UI_CHANNEL) == 1
        assert hub.subscriber_count(OVERLAY_CHANNEL, transport="websocket") == 1
        assert hub.metrics()["subscribers_by_transport"] == {"sse": 1, "websocket": 1}

        ui.close()
        overlay.close()
        with pytest.raises(RealtimeSubscriptionClosed):
            await ui.get()

    asyncio.run(scenario())


def test_realtime_hub_replays_shared_snapshots_only_while_channel_is_active() -> None:
    async def scenario() -> None:
        hub = RealtimeHub()
        first = hub.subscribe(UI_CHANNEL, transport="sse", maxsize=10, replay_latest=True)
        hub.publish(UI_CHANNEL, "playback", {"position": 10})
        hub.publish(UI_CHANNEL, "status", {"state": "playing"})
        await asyncio.sleep(0)

        second = hub.subscribe(UI_CHANNEL, transport="websocket", maxsize=10, replay_latest=True)
        await asyncio.sleep(0)
        assert second.get_nowait().data == {"position": 10}
        assert second.get_nowait().data == {"state": "playing"}

        first.close()
        second.close()
        third = hub.subscribe(UI_CHANNEL, transport="sse", maxsize=10, replay_latest=True)
        await asyncio.sleep(0)
        with pytest.raises(asyncio.QueueEmpty):
            third.get_nowait()
        third.close()

    asyncio.run(scenario())


def test_ui_snapshot_sampler_computes_once_for_multiple_subscribers(monkeypatch) -> None:
    calls = {"fast": 0, "status": 0}

    def fast_snapshot():
        calls["fast"] += 1
        return {"playing": True, "has_now_playing": True, "queue_length": 0, "position": 1}

    def full_snapshot():
        calls["status"] += 1
        return {"playing": True, "state": "playing", "queue": []}

    monkeypatch.setattr(routes, "_playback_state_fast_snapshot", fast_snapshot)
    monkeypatch.setattr(routes, "_status_payload", full_snapshot)

    async def scenario() -> None:
        first = realtime_hub.subscribe(UI_CHANNEL, transport="sse", maxsize=10)
        second = realtime_hub.subscribe(UI_CHANNEL, transport="websocket", maxsize=10)
        stop_event = asyncio.Event()
        task = asyncio.create_task(routes._ui_snapshot_sampler(stop_event))
        try:
            first_events = {
                (await asyncio.wait_for(first.get(), timeout=1)).event,
                (await asyncio.wait_for(first.get(), timeout=1)).event,
            }
            second_events = {
                (await asyncio.wait_for(second.get(), timeout=1)).event,
                (await asyncio.wait_for(second.get(), timeout=1)).event,
            }
            assert first_events == {"playback", "status"}
            assert second_events == {"playback", "status"}
        finally:
            stop_event.set()
            await task
            first.close()
            second.close()

    asyncio.run(scenario())
    assert calls == {"fast": 1, "status": 1}


def test_ui_snapshot_sampler_deduplicates_volatile_clock_and_age_ticks(monkeypatch) -> None:
    tick_state = {
        "mono": 100.0,
        "wall": 1_700_000_000.0,
        "position": 10.0,
        "fast_calls": 0,
        "status_calls": 0,
    }
    tick2_done = threading.Event()
    tick3_ready = threading.Event()
    publish_log: list[tuple[str, dict]] = []
    real_publish = realtime_hub.publish

    class _FakeClock:
        def monotonic(self) -> float:
            return tick_state["mono"]

        def time(self) -> float:
            return tick_state["wall"]

    monkeypatch.setattr(realtime_routes, "time", _FakeClock())

    def spy_publish(channel: str, event: str, data: dict) -> int:
        if channel == UI_CHANNEL:
            publish_log.append((event, dict(data)))
        return real_publish(channel, event, data)

    monkeypatch.setattr(realtime_hub, "publish", spy_publish)

    def fast_snapshot():
        tick_state["fast_calls"] += 1
        call_num = tick_state["fast_calls"]
        if call_num == 2:
            tick_state["mono"] += 6.0
            tick_state["wall"] += 6.0
        elif tick3_ready.is_set() and tick_state["position"] == 10.0:
            tick_state["wall"] += 6.0
            tick_state["position"] = 25.0
        else:
            tick_state["wall"] += 1.0
        return {
            "playing": True,
            "has_now_playing": True,
            "queue_length": 0,
            "position": tick_state["position"],
            "playback_runtime_time_in_state_sec": round(tick_state["mono"] - 99.0, 3),
            "ts": int(tick_state["wall"] * 1000),
        }

    def full_snapshot():
        tick_state["status_calls"] += 1
        payload = {
            "playing": True,
            "state": "playing",
            "queue": [],
            "position": tick_state["position"],
            "playback_runtime_time_in_state_sec": round(tick_state["mono"] - 99.0, 3),
            "jellyfin_last_sync_age_sec": round(tick_state["mono"] - 95.0, 3),
            "native_qt_telemetry_age_sec": round(tick_state["mono"] - 99.5, 3),
            "native_qt_overlay_renderer_rss_mb": 120.0 + tick_state["status_calls"],
            "qt_shell_supervisor_last_check_ts": tick_state["wall"],
            "qt_shell_display_boot_grace_remaining_sec": max(0.0, 120.0 - tick_state["mono"]),
        }
        if tick_state["status_calls"] == 2:
            tick2_done.set()
        return payload

    monkeypatch.setattr(routes, "_playback_state_fast_snapshot", fast_snapshot)
    monkeypatch.setattr(routes, "_status_payload", full_snapshot)

    async def scenario() -> None:
        sub = realtime_hub.subscribe(UI_CHANNEL, transport="websocket", maxsize=20)
        stop_event = asyncio.Event()
        task = asyncio.create_task(routes._ui_snapshot_sampler(stop_event))
        try:
            tick1_events = [
                await asyncio.wait_for(sub.get(), timeout=2.0),
                await asyncio.wait_for(sub.get(), timeout=2.0),
            ]
            assert [(item.event, item.data["position"]) for item in tick1_events] == [
                ("playback", 10.0),
                ("status", 10.0),
            ]
            assert tick1_events[0].data["ts"] == 1_700_000_001_000
            assert "jellyfin_last_sync_age_sec" in tick1_events[1].data
            seq_after_tick1 = realtime_hub.current_sequence(UI_CHANNEL)

            # Wait until idle ticks have re-evaluated both fast & full with changed clock/age fields.
            assert await asyncio.to_thread(tick2_done.wait, 5.0)
            for _ in range(3):
                await asyncio.sleep(0)
            assert realtime_hub.current_sequence(UI_CHANNEL) == seq_after_tick1
            with pytest.raises(asyncio.QueueEmpty):
                sub.get_nowait()
            assert [name for name, _data in publish_log] == ["playback", "status"]

            # Advance monotonic past 5s so the next tick also checks full status, and change position.
            tick_state["mono"] += 6.0
            tick3_ready.set()
            tick3_events = [
                await asyncio.wait_for(sub.get(), timeout=2.0),
                await asyncio.wait_for(sub.get(), timeout=2.0),
            ]
            assert [(item.event, item.data["position"]) for item in tick3_events] == [
                ("playback", 25.0),
                ("status", 25.0),
            ]
            assert tick3_events[0].data["ts"] > tick1_events[0].data["ts"]
        finally:
            tick3_ready.set()
            stop_event.set()
            await task
            sub.close()

    asyncio.run(scenario())
    assert tick_state["fast_calls"] >= 3
    assert tick_state["status_calls"] >= 3
    assert [name for name, _data in publish_log] == ["playback", "status", "playback", "status"]


def test_ui_websocket_retained_replay_marks_replay_true_without_tainting_live_events(
    realtime_client,
) -> None:
    with realtime_client.websocket_connect(
        "/ui/ws",
        subprotocols=["relaytv.realtime.v1"],
        headers={"origin": "http://testserver"},
    ) as ws1:
        assert ws1.receive_json()["event"] == "hello"

        realtime_hub.publish(UI_CHANNEL, "playback", {"playing": True, "position": 12})
        realtime_hub.publish(UI_CHANNEL, "queue", {"queue_length": 1})
        realtime_hub.publish(UI_CHANNEL, "status", {"state": "playing", "queue_length": 1})

        live_1 = [ws1.receive_json(), ws1.receive_json(), ws1.receive_json()]
        assert [item["event"] for item in live_1] == ["playback", "queue", "status"]
        assert all("replay" not in item for item in live_1)

        with realtime_client.websocket_connect(
            "/ui/ws",
            subprotocols=["relaytv.realtime.v1"],
            headers={"origin": "http://testserver"},
        ) as ws2:
            assert ws2.receive_json()["event"] == "hello"
            replayed_a = ws2.receive_json()
            replayed_b = ws2.receive_json()
            assert [replayed_a["event"], replayed_b["event"]] == ["playback", "status"]
            assert replayed_a["replay"] is True
            assert replayed_b["replay"] is True
            assert replayed_b["sequence"] > replayed_a["sequence"] + 1

            realtime_hub.publish(UI_CHANNEL, "queue", {"queue_length": 2})
            live_after_1 = ws1.receive_json()
            live_after_2 = ws2.receive_json()
            assert live_after_1["event"] == "queue"
            assert live_after_2["event"] == "queue"
            assert "replay" not in live_after_1
            assert "replay" not in live_after_2


def test_status_read_race_cannot_clobber_concurrent_playback_transition(
    realtime_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Real thread interleaving: GET /status observes playing=False, then pauses
    # inside _runtime_capabilities while a concurrent playback transition acquires
    # MPV_LOCK and starts playing. Status reconciliation must not overwrite the
    # active session back to "idle".
    status_in_flight = threading.Event()
    allow_status_finish = threading.Event()
    playing_flag = {"active": False}

    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"url": "https://example.com/old.mp4", "title": "Old Item"},
        raising=False,
    )
    monkeypatch.setattr(state, "QUEUE", [], raising=False)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(state, "persist_session", lambda: None)
    monkeypatch.setattr(player, "is_playing", lambda: playing_flag["active"])
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "playback_any_intent_loading", lambda: False)
    monkeypatch.setattr(player, "startup_session_restore_pending", lambda: False)
    monkeypatch.setattr(player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(player, "_qt_runtime_active", lambda **_: False)
    monkeypatch.setattr(player, "mpv_get_many", lambda props: {})

    def blocking_runtime_caps(*, playing: bool | None = None):
        status_in_flight.set()
        assert allow_status_finish.wait(timeout=3.0)
        return {"backend_ready": True, "native_qt_mpv_runtime_path": None}

    monkeypatch.setattr(routes, "_runtime_capabilities", blocking_runtime_caps)

    response_holder: list[object] = []
    errors: list[BaseException] = []

    def do_status_request() -> None:
        try:
            response_holder.append(realtime_client.get("/status"))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    req_thread = threading.Thread(target=do_status_request)
    req_thread.start()
    try:
        assert status_in_flight.wait(timeout=3.0)
        new_item = {"url": "https://example.com/new.mp4", "title": "New Item"}
        assert player.MPV_LOCK.acquire(timeout=2.0)
        try:
            # While MPV_LOCK is held (e.g. stop_mpv cleared the old player before
            # start_mpv marks is_playing=True), player.is_playing() is still False.
            # Without the MPV_LOCK guard, GET /status would clobber SESSION_STATE to "idle".
            state.set_now_playing(new_item)
            state.set_session_state("playing")
            allow_status_finish.set()
            req_thread.join(timeout=3.0)
            assert not req_thread.is_alive()
            playing_flag["active"] = True
        finally:
            player.MPV_LOCK.release()
    finally:
        if not allow_status_finish.is_set():
            allow_status_finish.set()
        req_thread.join(timeout=3.0)

    assert not errors
    assert len(response_holder) == 1
    res = response_holder[0]
    assert res.status_code == 200
    body = res.json()
    assert state.SESSION_STATE == "playing"
    assert state.NOW_PLAYING == new_item
    assert body["state"] == "playing"
    assert body["now_playing"]["title"] == "New Item"

    # Also prove that even after MPV_LOCK is released, a delayed reconcile_status_session
    # call re-checks player.is_playing() under MPV_LOCK instead of trusting stale playing=False.
    sess, now_playing, playing, paused = playback_service.reconcile_status_session(
        sess="playing",
        playing=False,
        paused=False,
    )
    assert sess == "playing"
    assert playing is True
    assert paused is False
    assert now_playing == new_item
    assert state.SESSION_STATE == "playing"


def test_stop_realtime_runtime_calls_hub_close_all() -> None:
    async def scenario() -> None:
        sub = realtime_hub.subscribe(UI_CHANNEL, transport="websocket", maxsize=4)
        await routes.start_realtime_runtime()
        await routes.stop_realtime_runtime()
        assert sub.closed is True
        assert realtime_hub.subscriber_count(UI_CHANNEL) == 0

    asyncio.run(scenario())


def test_ui_websocket_negotiates_protocol_and_receives_published_event(realtime_client) -> None:
    with realtime_client.websocket_connect(
        "/ui/ws",
        subprotocols=["relaytv.realtime.v1"],
        headers={"origin": "http://testserver"},
    ) as websocket:
        hello = websocket.receive_json()
        assert hello["version"] == 1
        assert hello["event"] == "hello"
        assert hello["sequence"] == 0
        assert hello["data"] == {
            "protocol_version": 1,
            "heartbeat_sec": 5,
            "replay": False,
        }
        assert websocket.accepted_subprotocol == "relaytv.realtime.v1"

        realtime_hub.publish(UI_CHANNEL, "queue", {"queue_length": 3})
        while True:
            event = websocket.receive_json()
            if event["event"] == "queue":
                break
        assert event["data"] == {"queue_length": 3}


def test_ui_websocket_accepts_originless_native_client(realtime_client) -> None:
    with realtime_client.websocket_connect(
        "/ui/ws",
        subprotocols=["relaytv.realtime.v1"],
    ) as websocket:
        assert websocket.receive_json()["event"] == "hello"


@pytest.mark.parametrize(
    ("subprotocols", "headers", "close_code"),
    [
        ([], {"origin": "http://testserver"}, 1002),
        (["relaytv.realtime.v1"], {"origin": "https://evil.example"}, 1008),
    ],
)
def test_ui_websocket_rejects_unsupported_protocol_or_foreign_origin(
    realtime_client,
    subprotocols: list[str],
    headers: dict[str, str],
    close_code: int,
) -> None:
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with realtime_client.websocket_connect(
            "/ui/ws",
            subprotocols=subprotocols,
            headers=headers,
        ):
            pass
    assert exc_info.value.code == close_code


def test_ui_websocket_rejects_application_messages(realtime_client) -> None:
    with realtime_client.websocket_connect(
        "/ui/ws",
        subprotocols=["relaytv.realtime.v1"],
        headers={"origin": "http://testserver"},
    ) as websocket:
        assert websocket.receive_json()["event"] == "hello"
        websocket.send_json({"command": "pause"})
        with pytest.raises(WebSocketDisconnect) as exc_info:
            websocket.receive_json()
    assert exc_info.value.code == 1008


def test_overlay_websocket_negotiates_and_receives_toast(realtime_client) -> None:
    with realtime_client.websocket_connect(
        "/x11/overlay/ws",
        subprotocols=["relaytv.realtime.v1"],
        headers={"origin": "http://testserver"},
    ) as websocket:
        hello = websocket.receive_json()
        assert hello["event"] == "hello"
        assert hello["sequence"] == 0
        assert websocket.accepted_subprotocol == "relaytv.realtime.v1"

        realtime_hub.publish(OVERLAY_CHANNEL, "toast", {"type": "toast", "text": "Ready"})
        toast = websocket.receive_json()
        assert toast["event"] == "toast"
        assert toast["data"] == {"type": "toast", "text": "Ready"}

    assert realtime_hub.subscriber_count(OVERLAY_CHANNEL, transport="websocket") == 0


def test_overlay_websocket_rejects_foreign_browser_origin(realtime_client) -> None:
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with realtime_client.websocket_connect(
            "/x11/overlay/ws",
            subprotocols=["relaytv.realtime.v1"],
            headers={"origin": "https://evil.example"},
        ):
            pass
    assert exc_info.value.code == 1008


def test_x11_overlay_page_prefers_websocket_and_retains_sse_fallback(realtime_client) -> None:
    response = realtime_client.get("/x11/overlay")

    assert response.status_code == 200
    assert re.search(
        r'<script src="/static/ui/realtime_transport\.js\?v=\d+"></script>', response.text
    )
    assert "RelayTVRealtime.createPolicy" in response.text
    assert "new WebSocket" in response.text
    assert "new EventSource" in response.text
    assert "/realtime/capabilities" in response.text
    assert "/x11/overlay/ws" in response.text
    assert "/x11/overlay/events" in response.text
    assert "retireOverlayRealtime(active, 'stream_stale', 'stale')" in response.text
    assert "loadOverlayRealtimeCapabilities({force:true})" in response.text


def test_browser_delegates_application_sequence_handling(realtime_client) -> None:
    source = realtime_client.get("/static/ui/app.js")

    assert source.status_code == 200
    assert "RelayTVRealtime.createSequenceTracker()" in source.text
    assert "__uiRealtimeSequence.accept(name, sequence)" in source.text


def test_browser_delegates_stale_and_reprobe_policy(realtime_client) -> None:
    source = realtime_client.get("/static/ui/app.js")

    assert source.status_code == 200
    assert "_closeUiEventStream('stale')" in source.text
    assert "_loadUiRealtimeCapabilities({force:true})" in source.text


def test_nginx_tls_example_forwards_scheme_to_trusted_uvicorn() -> None:
    api_doc = (Path(__file__).resolve().parents[1] / "docs" / "API.md").read_text(encoding="utf-8")

    assert "proxy_set_header X-Forwarded-Proto $scheme;" in api_doc
    assert "`--forwarded-allow-ips`" in api_doc


def test_sse_adapters_preserve_legacy_wire_framing() -> None:
    class ConnectedRequest:
        async def is_disconnected(self) -> bool:
            return False

    async def scenario() -> None:
        ui_response = await routes._ui_events_sse(ConnectedRequest())
        ui_stream = ui_response.body_iterator
        overlay_response = await routes._x11_overlay_sse()
        overlay_stream = overlay_response.body_iterator
        try:
            ui_hello = await anext(ui_stream)
            overlay_hello = await anext(overlay_stream)
            assert ui_hello.startswith("event: hello\ndata: {")
            assert '"type":"hello"' in ui_hello
            assert overlay_hello.startswith('data: {"type": "hello", "ts": ')

            realtime_hub.publish(UI_CHANNEL, "queue", {"queue_length": 2})
            realtime_hub.publish(
                OVERLAY_CHANNEL,
                "toast",
                {"type": "toast", "text": "Ready"},
            )
            assert await asyncio.wait_for(anext(ui_stream), timeout=1) == (
                'event: queue\ndata: {"queue_length":2}\n\n'
            )
            assert await asyncio.wait_for(anext(overlay_stream), timeout=1) == (
                'data: {"type":"toast","text":"Ready"}\n\n'
            )
        finally:
            await ui_stream.aclose()
            await overlay_stream.aclose()

    asyncio.run(scenario())


def test_overlay_websocket_session_shields_teardown_under_anyio_cancel_scope(
    monkeypatch,
) -> None:
    import anyio
    import threading
    from starlette.websockets import WebSocket

    entered_snapshot = threading.Event()
    release_snapshot = threading.Event()
    orig_fast = routes._playback_state_fast_snapshot

    def _blocked_fast():
        entered_snapshot.set()
        release_snapshot.wait(timeout=2.0)
        return orig_fast()

    monkeypatch.setattr(routes, "_playback_state_fast_snapshot", _blocked_fast)

    async def scenario() -> None:
        send_tx, send_rx = anyio.create_memory_object_stream(16)
        recv_tx, recv_rx = anyio.create_memory_object_stream(16)
        scope = {
            "type": "websocket",
            "scheme": "ws",
            "path": "/x11/overlay/ws",
            "headers": [
                (b"host", b"testserver"),
                (b"origin", b"http://testserver"),
                (b"sec-websocket-protocol", b"relaytv.realtime.v1"),
            ],
            "subprotocols": ["relaytv.realtime.v1"],
        }
        await recv_tx.send({"type": "websocket.connect"})
        ws = WebSocket(scope, receive=recv_rx.receive, send=send_tx.send)

        with anyio.CancelScope() as cs:
            async def _cancel_when_in_flight() -> None:
                await asyncio.to_thread(entered_snapshot.wait, 2.0)
                await recv_tx.send({"type": "websocket.disconnect", "code": 1000})
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                cs.cancel()
                threading.Timer(0.02, release_snapshot.set).start()

            canceller = asyncio.create_task(_cancel_when_in_flight())
            try:
                await routes._x11_overlay_websocket_session(ws)
                await anyio.sleep_forever()
            finally:
                release_snapshot.set()
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(canceller, return_exceptions=True)

        assert cs.cancelled_caught is True
        assert realtime_hub.subscriber_count(OVERLAY_CHANNEL, transport="websocket") == 0

    try:
        anyio.run(scenario)
    finally:
        release_snapshot.set()


def test_zero_subscribers_skips_copy_and_retention():
    class Unobserved:
        def __deepcopy__(self, memo):
            pytest.fail("unobserved event copied")

    hub = RealtimeHub()
    assert hub.publish(UI_CHANNEL, "playback", {"item": Unobserved()}) == 0
    assert not hub._latest_snapshots
    assert hub.current_sequence(UI_CHANNEL) == 1


def test_unsubscribe_during_copy_drops_replay_without_waiting():
    hub = RealtimeHub()
    entered, release = threading.Event(), threading.Event()

    class Blocked:
        def __deepcopy__(self, memo):
            entered.set()
            release.wait(5)
            return "copied"

    async def scenario():
        sub = hub.subscribe(UI_CHANNEL, transport="websocket", maxsize=2)
        publish = asyncio.create_task(asyncio.to_thread(
            hub.publish, UI_CHANNEL, "playback", {"item": Blocked()}
        ))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.wait_for(asyncio.to_thread(sub.close), 1)
        finally:
            release.set()
        assert await publish == 0
        assert not hub._latest_snapshots

    asyncio.run(scenario())


def test_overlay_only_sampler_publishes_visibility_transitions(monkeypatch):
    hub = RealtimeHub()
    monkeypatch.setattr(realtime_routes, "realtime_hub", hub)
    samples = iter(range(1, 5))

    def sample():
        n = next(samples)
        return {"state": "playing", "position": n, "duration": n + 100, "volume": n,
                "mute": bool(n % 2), "queue_length": n, "dvr": {"end": n},
                "idle_dashboard_enabled": n < 4}

    monkeypatch.setattr(routes, "_playback_state_fast_snapshot", sample)

    async def scenario():
        sub = hub.subscribe(OVERLAY_CHANNEL, transport="websocket", maxsize=3)
        stop = asyncio.Event()
        task = asyncio.create_task(realtime_routes._ui_snapshot_sampler(stop))
        try:
            initial = await asyncio.wait_for(sub.get(), 2)
            changed = await asyncio.wait_for(sub.get(), 3)
            assert initial.data["state"]["idle_dashboard_enabled"] is True
            assert changed.data["state"]["idle_dashboard_enabled"] is False
        finally:
            stop.set()
            await task
            sub.close()

    asyncio.run(scenario())
