# SPDX-License-Identifier: GPL-3.0-only
import pytest
from fastapi.testclient import TestClient

from relaytv_app import playback_service, routes
from relaytv_app.main import create_app


def test_play_route_uses_smart_item_and_resume_position(monkeypatch) -> None:
    play_calls: list[dict[str, object]] = []

    monkeypatch.setattr(
        routes,
        "_smart_item_from_url",
        lambda url: {"url": url, "title": "Smart", "resume_pos": 22.0},
    )
    monkeypatch.setattr(
        routes.player,
        "play_item",
        lambda item, **kwargs: (
            play_calls.append({"item": item, **kwargs})
            or {"url": item["url"], "title": item["title"]}
        ),
    )

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/play", json={"url": "https://example.com/video.mp4", "use_ytdlp": False, "cec": True}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "playing"
    assert play_calls == [
        {
            "item": {"url": "https://example.com/video.mp4", "title": "Smart", "resume_pos": 22.0},
            "use_resolver": False,
            "cec": True,
            "clear_queue": True,
            "mode": "play",
            "start_pos": 22.0,
        }
    ]


def test_next_route_advances_queue_and_hides_internal_method(monkeypatch) -> None:
    calls: list[tuple[str, bool]] = []

    monkeypatch.setattr(
        routes.player,
        "advance_queue_playback",
        lambda mode, prefer_playlist_next=True, poll_sleep=None: (
            calls.append((mode, bool(prefer_playlist_next)))
            or {
                "status": "playing_next",
                "now_playing": {"title": "Next"},
                "method": "dequeue_play_item",
            }
        ),
    )

    client = TestClient(create_app(testing=True))
    response = client.post("/next")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "playing_next"
    assert body["now_playing"]["title"] == "Next"
    assert "method" not in body
    assert calls == [("next", True)]


def test_play_at_route_schedules_delayed_play(monkeypatch) -> None:
    timer_calls: list[dict[str, object]] = []

    class FakeTimer:
        def __init__(self, interval, function, args=None, kwargs=None):
            self.daemon = False
            timer_calls.append(
                {
                    "interval": interval,
                    "function": function,
                    "args": args,
                    "kwargs": kwargs,
                    "timer": self,
                }
            )

        def start(self):
            timer_calls[-1]["started"] = True
            timer_calls[-1]["daemon"] = self.daemon

        def cancel(self):
            timer_calls[-1]["cancelled"] = True

    from relaytv_app.routes import playback as playback_routes

    playback_routes.cancel_scheduled_play_at_timers()
    monkeypatch.setattr(routes.threading, "Timer", FakeTimer)

    try:
        client = TestClient(create_app(testing=True))
        response = client.post(
            "/play_at",
            json={"url": "https://example.com/future.mp4", "start_at": routes.time.time() + 60.0},
        )

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["url"] == "https://example.com/future.mp4"
        assert timer_calls[-1]["daemon"] is True
        assert timer_calls[-1]["started"] is True
        assert 0.0 < float(timer_calls[-1]["interval"]) <= 61.0
    finally:
        playback_routes.cancel_scheduled_play_at_timers()


def test_previous_route_restarts_current_item_when_position_is_past_threshold(monkeypatch) -> None:
    commands: list[list[object]] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_get", lambda prop: 8.0)
    monkeypatch.setattr(
        routes.player,
        "mpv_command",
        lambda command: commands.append(list(command)) or {"error": "success"},
    )

    client = TestClient(create_app(testing=True))
    response = client.post("/previous")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "action": "restart"}
    assert commands == [["seek", 0.0, "absolute"]]


def test_share_route_requests_cec_takeover_by_default(monkeypatch) -> None:
    observed: dict[str, object] = {}

    monkeypatch.setattr(
        routes, "_smart_item_from_url", lambda url: {"url": url, "resume_pos": 11.0}
    )

    def fake_play_item(item, use_resolver, cec, clear_queue, mode, start_pos=None):
        observed.update(
            {
                "item": item,
                "use_resolver": use_resolver,
                "cec": cec,
                "clear_queue": clear_queue,
                "mode": mode,
                "start_pos": start_pos,
            }
        )
        return {"url": item["url"]}

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    client = TestClient(create_app(testing=True))
    response = client.post("/share", json={"url": "https://example.test/video"})

    assert response.status_code == 200
    assert response.json()["status"] == "playing"
    assert response.json()["source"] == "share_target"
    assert observed == {
        "item": {"url": "https://example.test/video", "resume_pos": 11.0},
        "use_resolver": True,
        "cec": True,
        "clear_queue": True,
        "mode": "share",
        "start_pos": 11.0,
    }


def test_share_target_get_redirects_into_the_ui(monkeypatch) -> None:
    """The share target hands off to the UI; it must not play anything itself.

    A GET is reachable from any page the operator visits — an <img> or a
    prefetch issues it and the side effect lands even though the response is
    discarded — so the playback call belongs behind the UI's JSON POST.
    """
    monkeypatch.setattr(routes, "_smart_item_from_url", lambda url: {"url": url})

    def _fail(*args, **kwargs):
        raise AssertionError("the share target must not start playback")

    monkeypatch.setattr(routes.player, "play_item", _fail)

    client = TestClient(create_app(testing=True))
    response = client.get(
        "/share", params={"url": "https://example.test/video"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/ui?share=https%3A%2F%2Fexample.test%2Fvideo"


def test_share_target_get_still_rejects_a_missing_link() -> None:
    client = TestClient(create_app(testing=True))
    assert client.get("/share", follow_redirects=False).status_code == 400


def test_smart_route_queues_when_currently_playing(monkeypatch) -> None:
    persist_calls: list[bool] = []
    prefetch_calls: list[dict[str, object]] = []
    prime_calls: list[bool] = []
    toast_calls: list[tuple[dict[str, object], str]] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes,
        "_smart_item_from_url",
        lambda url, lightweight=False: {"url": url, "lightweight": lightweight},
    )
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(
        routes.state, "NOW_PLAYING", {"url": "https://example.com/current.mp4"}, raising=False
    )
    monkeypatch.setattr(routes.state, "persist_queue", lambda: persist_calls.append(True))
    monkeypatch.setattr(
        routes.player, "prefetch_queue_item_stream", lambda item: prefetch_calls.append(dict(item))
    )
    monkeypatch.setattr(
        routes.player,
        "prime_mpv_up_next_from_queue",
        lambda force=False: prime_calls.append(bool(force)),
    )
    monkeypatch.setattr(
        routes,
        "_push_queue_added_toast_async",
        lambda item, label: toast_calls.append((dict(item), label)),
    )

    client = TestClient(create_app(testing=True))
    response = client.post("/smart", json={"url": "https://example.com/queued.mp4"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "queued"
    assert body["queue_length"] == 1
    assert routes.state.QUEUE == [{"url": "https://example.com/queued.mp4", "lightweight": True}]
    assert persist_calls == [True]
    assert prefetch_calls == [{"url": "https://example.com/queued.mp4", "lightweight": True}]
    assert prime_calls == [True]
    assert toast_calls == [
        (
            {"url": "https://example.com/queued.mp4", "lightweight": True},
            "https://example.com/queued.mp4",
        )
    ]


def test_smart_route_plays_when_idle(monkeypatch) -> None:
    play_calls: list[dict[str, object]] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(
        routes,
        "_smart_item_from_url",
        lambda url: {"url": url, "title": "Smart Play", "resume_pos": 9.0},
    )
    monkeypatch.setattr(
        routes.player,
        "play_item",
        lambda item, **kwargs: (
            play_calls.append({"item": item, **kwargs})
            or {"url": item["url"], "title": item["title"]}
        ),
    )

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/smart", json={"url": "https://example.com/play.mp4", "use_ytdlp": False, "cec": True}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "playing"
    assert play_calls == [
        {
            "item": {
                "url": "https://example.com/play.mp4",
                "title": "Smart Play",
                "resume_pos": 9.0,
            },
            "use_resolver": False,
            "cec": True,
            "clear_queue": True,
            "mode": "smart_play",
            "start_pos": 9.0,
        }
    ]


def test_play_now_route_preserves_current_and_uses_resolved_resume(monkeypatch) -> None:
    persisted: list[dict] = []
    queue_events: list[dict[str, object]] = []
    play_calls: list[dict[str, object]] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player, "mpv_get", lambda prop: 37.0 if prop == "time-pos" else 120.0
    )
    monkeypatch.setattr(routes.player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"url": "https://example.com/current.mp4", "title": "Current"},
        raising=False,
    )
    monkeypatch.setattr(
        routes.state,
        "QUEUE",
        [{"url": "https://example.com/queued.mp4", "title": "Queued"}],
        raising=False,
    )
    monkeypatch.setattr(
        routes.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: None)
    monkeypatch.setattr(
        routes,
        "_ui_event_push_queue",
        lambda action, **payload: queue_events.append({"action": action, **payload}),
    )

    def fake_play_item(
        item, use_resolver=True, cec=False, clear_queue=False, mode="play_now", start_pos=None
    ):
        play_calls.append(
            {
                "item": dict(item) if isinstance(item, dict) else item,
                "use_resolver": use_resolver,
                "cec": cec,
                "clear_queue": clear_queue,
                "mode": mode,
                "start_pos": start_pos,
            }
        )
        return {"url": item["url"] if isinstance(item, dict) else item, "title": "History Item"}

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/play_now",
        json={
            "url": "https://example.com/history.mp4",
            "title": "History Item",
            "resume_pos": 12.5,
            "history_id": "hist-1",
            "resolved_source_url": "https://example.com/watch",
            "resolved_stream": "https://cdn.example.com/history.mp4",
            "resolved_audio": "https://cdn.example.com/history.m4a",
            "resolved_at": 1234.5,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["preserved"]["url"] == "https://example.com/current.mp4"
    assert body["preserved"]["resume_pos"] == 37.0
    assert routes.state.QUEUE[0]["_relaytv_interrupt_preserved"] is True
    assert persisted[-1]["queue"][0]["url"] == "https://example.com/current.mp4"
    assert play_calls == [
        {
            "item": {
                "url": "https://example.com/history.mp4",
                "title": "History Item",
                "history_id": "hist-1",
                "_resolved_source_url": "https://example.com/watch",
                "_resolved_stream": "https://cdn.example.com/history.mp4",
                "_resolved_audio": "https://cdn.example.com/history.m4a",
                "_resolved_at": 1234.5,
            },
            "use_resolver": True,
            "cec": False,
            "clear_queue": False,
            "mode": "play_now",
            "start_pos": 12.5,
        }
    ]
    assert queue_events[-1]["action"] == "play_now"


def test_play_now_route_rolls_back_preserved_current_when_start_fails(monkeypatch) -> None:
    persisted: list[dict] = []
    queue_events: list[dict[str, object]] = []
    existing = {"url": "https://example.com/queued.mp4", "title": "Queued"}

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player, "mpv_get", lambda prop: 37.0 if prop == "time-pos" else 120.0
    )
    monkeypatch.setattr(routes.player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "url": "https://jellyfin.example/title.m3u8",
            "title": "Jellyfin Title",
            "provider": "jellyfin",
        },
        raising=False,
    )
    monkeypatch.setattr(routes.state, "QUEUE", [existing], raising=False)
    monkeypatch.setattr(
        routes.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(
        routes,
        "_ui_event_push_queue",
        lambda action, **payload: queue_events.append({"action": action, **payload}),
    )

    def fake_play_item(*args, **kwargs):
        raise routes.HTTPException(status_code=400, detail="resolver failed")

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    client = TestClient(create_app(testing=True))
    response = client.post("/play_now", json={"url": "https://youtube.com/watch?v=blocked"})

    assert response.status_code == 400
    assert routes.state.QUEUE == [existing]
    assert persisted[0]["queue"][0]["title"] == "Jellyfin Title"
    assert persisted[-1]["queue"] == [existing]
    assert queue_events[-1]["action"] == "play_now_rollback"
    assert queue_events[-1]["queue"] == [existing]


def test_play_now_bot_check_failure_pushes_warn_toast(monkeypatch) -> None:
    toasts: list[dict] = []
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: toasts.append(dict(kwargs)))

    def fake_play_item(*args, **kwargs):
        raise routes.player.YouTubeBotCheckError(
            status_code=400,
            detail="yt-dlp failed: YouTube requires anti-bot verification/cookies.",
        )

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/play_now",
        json={"url": "https://www.youtube.com/watch?v=blocked", "title": "Blocked Video"},
    )

    assert response.status_code == 400
    assert len(toasts) == 1
    assert "bot check" in toasts[0]["text"].lower()
    assert "Blocked Video" in toasts[0]["text"]
    assert toasts[0]["level"] == "warn"


def test_play_now_post_live_processing_advances_queue(monkeypatch) -> None:
    queued = {"url": "https://example.com/next.mp4", "title": "Next Video"}
    routes.state.QUEUE = [queued]

    def unavailable(*args, **kwargs):
        raise routes.player.YouTubePostLiveProcessingError("Processing Live")

    def advance(*, mode, prefer_playlist_next):
        assert mode == "play_next"
        assert prefer_playlist_next is False
        routes.state.QUEUE.pop(0)
        return {"status": "playing_next", "now_playing": queued}

    monkeypatch.setattr(routes.playback_service, "play_now", unavailable)
    monkeypatch.setattr(routes.playback_service, "advance_queue", advance)
    monkeypatch.setattr(routes, "_ui_event_push_queue", lambda *args, **kwargs: None)

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/play_now",
        json={"url": "https://youtube.com/watch?v=processing", "title": "Processing Live"},
    )

    assert response.status_code == 200
    assert response.json()["action"] == "skipped_post_live_processing"
    assert response.json()["now_playing"] == queued
    assert response.json()["queue_length"] == 0


def test_play_now_non_botcheck_failure_does_not_toast(monkeypatch) -> None:
    toasts: list[dict] = []
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: toasts.append(dict(kwargs)))

    def fake_play_item(*args, **kwargs):
        raise routes.HTTPException(status_code=400, detail="yt-dlp failed: timed out")

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    client = TestClient(create_app(testing=True))
    response = client.post("/play_now", json={"url": "https://example.com/flaky.mp4"})

    assert response.status_code == 400
    assert toasts == []


def test_play_now_upcoming_premiere_pushes_warn_toast(monkeypatch) -> None:
    toasts: list[dict] = []
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: toasts.append(dict(kwargs)))

    def fake_play_item(*args, **kwargs):
        raise routes.player.YouTubeUpcomingError(
            reason="Premieres in 22 hours",
            url="https://www.youtube.com/watch?v=LOpmhBbWXLQ",
        )

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/play_now",
        json={
            "url": "https://www.youtube.com/watch?v=LOpmhBbWXLQ",
            "title": "Bible Study Premiere",
        },
    )

    assert response.status_code == 400
    assert "not premiered yet (Premieres in 22 hours)" in response.json()["detail"]
    assert len(toasts) == 1
    assert "Premieres in 22 hours" in toasts[0]["text"]
    assert "Bible Study Premiere" in toasts[0]["text"]
    assert toasts[0]["level"] == "warn"


def test_play_now_post_live_processing_pushes_warn_toast(monkeypatch) -> None:
    toasts: list[dict] = []
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: toasts.append(dict(kwargs)))

    def unavailable(*args, **kwargs):
        raise routes.player.YouTubePostLiveProcessingError("Processing Live")

    def advance(*, mode, prefer_playlist_next):
        return {"status": "playing_next", "now_playing": None}

    monkeypatch.setattr(routes.playback_service, "play_now", unavailable)
    monkeypatch.setattr(routes.playback_service, "advance_queue", advance)
    monkeypatch.setattr(routes, "_ui_event_push_queue", lambda *args, **kwargs: None)

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/play_now",
        json={"url": "https://youtube.com/watch?v=processing", "title": "Processing Live"},
    )

    assert response.status_code == 200
    assert len(toasts) == 1
    assert "processing replay" in toasts[0]["text"].lower()
    assert "Processing Live" in toasts[0]["text"]
    assert toasts[0]["level"] == "warn"


def test_play_route_upcoming_premiere_pushes_warn_toast(monkeypatch) -> None:
    toasts: list[dict] = []
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: toasts.append(dict(kwargs)))

    def fake_play_item(*args, **kwargs):
        raise routes.player.YouTubeUpcomingError(
            reason="Premieres in 5 minutes",
            url="https://www.youtube.com/watch?v=LOpmhBbWXLQ",
        )

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/play",
        json={"url": "https://www.youtube.com/watch?v=LOpmhBbWXLQ"},
    )

    assert response.status_code == 400
    assert len(toasts) == 1
    assert "Premieres in 5 minutes" in toasts[0]["text"]
    assert toasts[0]["level"] == "warn"


def test_close_route_preserves_queue_and_returns_closed_session(monkeypatch) -> None:
    session_updates: list[dict[str, object]] = []
    stop_shell_calls: list[bool] = []
    stop_mpv_calls: list[bool] = []
    queue = [{"url": "https://example.com/next.mp4", "title": "Next"}]

    monkeypatch.setattr(routes.state, "QUEUE", queue, raising=False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing")
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"url": "https://example.com/current.mp4", "title": "Current"},
        raising=False,
    )
    monkeypatch.setattr(
        routes.state, "update_session", lambda **values: session_updates.append(values) or True
    )
    monkeypatch.setattr(routes.player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(routes.player, "_idle_dashboard_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(
        routes.player, "mpv_get", lambda prop: 42.0 if prop == "time-pos" else 100.0
    )
    monkeypatch.setattr(
        routes.player, "stop_playback_keep_qt_shell", lambda: stop_shell_calls.append(True) or True
    )
    monkeypatch.setattr(
        routes.player,
        "stop_mpv",
        lambda restart_splash=True: stop_mpv_calls.append(bool(restart_splash)),
    )
    monkeypatch.setattr(routes.player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes, "_jellyfin_emit_stopped_hint", lambda *args, **kwargs: None)

    client = TestClient(create_app(testing=True))
    response = client.post("/close")

    assert response.status_code == 200
    assert response.json()["status"] == "closed"
    assert response.json()["resume_available"] is True
    assert response.json()["kept_player_shell"] is True
    assert routes.state.QUEUE == queue
    assert len(session_updates) == 1
    assert session_updates[0]["now_playing"]["closed"] is True
    assert session_updates[0]["now_playing"]["resume_pos"] == 42.0
    assert session_updates[0]["session_state"] == "closed"
    assert stop_shell_calls == [True]
    assert stop_mpv_calls == []


def test_clear_now_playing_route_advances_queue_and_discards_temporary_state(monkeypatch) -> None:
    calls: list[tuple[str, bool]] = []
    routes._TEMP_PLAYBACK_STACK.clear()
    routes._TEMP_PLAYBACK_STACK.append(
        {
            "id": "frame-1",
            "resume": True,
            "snapshot": {"now_playing": {"url": "https://example.com/interrupted.mp4"}},
        }
    )

    monkeypatch.setattr(
        routes.state, "QUEUE", [{"url": "https://example.com/next.mp4"}], raising=False
    )
    monkeypatch.setattr(
        routes.player,
        "advance_queue_playback",
        lambda mode, prefer_playlist_next=True, poll_sleep=None: (
            calls.append((mode, bool(prefer_playlist_next)))
            or {
                "status": "playing_next",
                "now_playing": {"title": "Next"},
                "method": "dequeue_play_item",
            }
        ),
    )

    try:
        client = TestClient(create_app(testing=True))
        response = client.post("/now_playing/clear")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "playing_next"
        assert body["now_playing"]["title"] == "Next"
        assert "method" not in body
        assert calls == [("next", True)]
        assert routes._TEMP_PLAYBACK_STACK == []
    finally:
        routes._TEMP_PLAYBACK_STACK.clear()


def test_clear_resumable_session_route_stops_and_clears_state(monkeypatch) -> None:
    stop_calls: list[bool] = []
    persist_calls: list[bool] = []
    session_writes: list[dict] = []

    monkeypatch.setattr(
        routes.state, "NOW_PLAYING", {"url": "https://example.com/current.mp4"}, raising=False
    )
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(routes.state, "SESSION_POSITION", 42.0, raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: persist_calls.append(True))
    monkeypatch.setattr(routes.player, "stop_mpv", lambda *args, **kwargs: stop_calls.append(True))
    # Record the durable writes without performing them. Asserting on the
    # session's resulting state rather than on which setters were called keeps
    # this honest about the outcome, which is what the route promises.
    monkeypatch.setattr(
        routes.state,
        "_persist_session_payload",
        lambda payload, version=None: session_writes.append(payload) or True,
    )

    client = TestClient(create_app(testing=True))
    response = client.post("/resume/clear")

    assert response.status_code == 200
    assert response.json() == {"status": "cleared", "resume_available": False}
    assert stop_calls == [True]
    assert routes.state.NOW_PLAYING is None
    assert routes.state.SESSION_POSITION is None
    assert routes.state.SESSION_STATE == "idle"
    # Cleared as one mutation, so no intermediate combination is ever written.
    assert len(session_writes) == 1
    assert session_writes[0]["now_playing"] is None
    assert session_writes[0]["session_position"] is None
    assert session_writes[0]["session_state"] == "idle"
    assert persist_calls == [True]


def test_clear_resumable_session_keeps_idle_dashboard_shell(monkeypatch) -> None:
    """Discarding a closed session must not tear down the Qt shell."""
    stop_all_calls: list[object] = []
    keep_calls: list[bool] = []

    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"url": "https://example.com/a.mp4"}, raising=False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(
        routes.state, "_persist_session_payload", lambda payload, version=None: True
    )
    monkeypatch.setattr(routes, "_idle_visual_surface_enabled_for_player", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(
        routes.playback_service, "stop_keep_shell", lambda: keep_calls.append(True) or True
    )
    monkeypatch.setattr(
        routes.playback_service, "stop_all", lambda *a, **k: stop_all_calls.append((a, k))
    )
    monkeypatch.setattr(routes.player, "stop_mpv", lambda *a, **k: stop_all_calls.append("stop_mpv"))

    response = TestClient(create_app(testing=True)).post("/resume/clear")

    assert response.status_code == 200
    assert keep_calls == [True]
    assert stop_all_calls == []


def test_stop_route_preserves_resumable_current_item(monkeypatch) -> None:
    session_updates: list[dict[str, object]] = []
    stop_calls: list[bool] = []
    history_calls: list[dict[str, object]] = []
    jellyfin_calls: list[tuple[object, object]] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(
        routes.player, "mpv_get", lambda prop: 31.5 if prop == "time-pos" else 120.0
    )
    monkeypatch.setattr(routes.player, "stop_mpv", lambda *args, **kwargs: stop_calls.append(True))
    monkeypatch.setattr(
        routes.player,
        "update_history_progress",
        lambda item, position_sec=None, duration_sec=None, force=False: history_calls.append(
            {
                "item": item,
                "position_sec": position_sec,
                "duration_sec": duration_sec,
                "force": force,
            }
        ),
    )
    monkeypatch.setattr(
        routes, "_jellyfin_emit_stopped_hint", lambda pos, dur: jellyfin_calls.append((pos, dur))
    )
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"url": "https://example.com/current.mp4", "title": "Current", "jellyfin_item_id": "jf-1"},
        raising=False,
    )
    monkeypatch.setattr(
        routes.state, "update_session", lambda **values: session_updates.append(values) or True
    )

    client = TestClient(create_app(testing=True))
    response = client.post("/stop")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "stopped"
    assert body["resume_available"] is True
    assert body["position"] == 31.5
    assert len(session_updates) == 1
    assert session_updates[0]["now_playing"]["closed"] is True
    assert session_updates[0]["now_playing"]["resume_pos"] == 31.5
    assert session_updates[0]["session_position"] == 31.5
    assert session_updates[0]["session_state"] == "closed"
    assert stop_calls == [True]
    assert history_calls[-1]["position_sec"] == 31.5
    assert history_calls[-1]["duration_sec"] == 120.0
    assert jellyfin_calls == [(31.5, 120.0)]


def test_play_temporary_route_captures_current_state_and_starts_watchdog(monkeypatch) -> None:
    play_calls: list[dict[str, object]] = []
    set_calls: list[tuple[str, object]] = []
    toast_calls: list[dict[str, object]] = []
    thread_calls: list[dict[str, object]] = []

    class FakeThread:
        def __init__(self, *, target, args=(), daemon=None, **kwargs):
            thread_calls.append(
                {"target": target, "args": args, "daemon": daemon, "kwargs": kwargs}
            )

        def start(self):
            thread_calls[-1]["started"] = True

    routes._TEMP_PLAYBACK_STACK.clear()
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player, "mpv_get_many", lambda props: {"time-pos": 14.25, "pause": False}
    )
    monkeypatch.setattr(
        routes.player, "mpv_set", lambda prop, value: set_calls.append((prop, value))
    )
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"url": "https://example.com/current.mp4", "title": "Current"},
        raising=False,
    )
    monkeypatch.setattr(
        routes.state, "QUEUE", [{"url": "https://example.com/queued.mp4"}], raising=False
    )
    monkeypatch.setattr(
        routes, "_push_overlay_toast", lambda **kwargs: toast_calls.append(dict(kwargs))
    )
    monkeypatch.setattr(routes.threading, "Thread", FakeThread)
    monkeypatch.setattr(
        routes.player,
        "play_item",
        lambda item, **kwargs: (
            play_calls.append({"item": item, **kwargs})
            or {"url": item, "title": "Temporary", "thumbnail": "https://example.com/temp.jpg"}
        ),
    )

    try:
        client = TestClient(create_app(testing=True))
        response = client.post(
            "/play_temporary",
            json={
                "url": "https://example.com/temp.mp4",
                "timeout_sec": 12.5,
                "volume_override": 0.4,
            },
        )

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["stack_depth"] == 1
        assert body["now_playing"]["title"] == "Temporary"
        assert set_calls == [("volume", 40.0)]
        frame = routes._TEMP_PLAYBACK_STACK[-1]
        # The clip plays under the generation the frame records, so any later
        # command claims a newer one and retires the frame.
        assert isinstance(frame["intent"], int)
        assert play_calls == [
            {
                "item": "https://example.com/temp.mp4",
                "use_resolver": True,
                "cec": False,
                "clear_queue": False,
                "mode": "play_temporary",
                "playback_intent": frame["intent"],
            }
        ]
        assert frame["id"] == body["temporary_id"]
        assert frame["resume"] is True
        assert frame["snapshot"]["now_playing"]["title"] == "Current"
        assert frame["snapshot"]["position"] == 14.25
        # Restore never rewrites the queue, so the frame does not carry one.
        assert "queue" not in frame["snapshot"]
        assert toast_calls[-1]["text"] == "Temporary playback: Temporary"
        assert thread_calls[-1]["args"] == (body["temporary_id"], 12.5)
        assert thread_calls[-1]["daemon"] is True
        assert thread_calls[-1]["started"] is True
    finally:
        routes._TEMP_PLAYBACK_STACK.clear()


def test_play_temporary_cancel_route_restores_top_frame(monkeypatch) -> None:
    restored: list[dict] = []
    routes._TEMP_PLAYBACK_STACK.clear()
    routes._TEMP_PLAYBACK_STACK.append(
        {
            "id": "frame-1",
            "resume": True,
            "snapshot": {"now_playing": {"url": "https://example.com/current.mp4"}},
        }
    )
    monkeypatch.setattr(
        playback_service,
        "restore_playback_state",
        lambda snapshot, **_kw: restored.append(dict(snapshot)) or True,
    )

    try:
        client = TestClient(create_app(testing=True))
        response = client.post("/play_temporary/cancel")

        assert response.status_code == 200
        assert response.json() == {"ok": True, "stack_depth": 0}
        assert restored == [{"now_playing": {"url": "https://example.com/current.mp4"}}]
        assert routes._TEMP_PLAYBACK_STACK == []
    finally:
        routes._TEMP_PLAYBACK_STACK.clear()


def test_resume_session_route_uses_resolved_stream_without_relookup(monkeypatch) -> None:
    load_calls: list[dict[str, object]] = []
    start_calls: list[dict[str, object]] = []

    monkeypatch.setattr(routes.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(routes.state, "SESSION_POSITION", 42.5, raising=False)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "url": "https://youtube.com/watch?v=abc",
            "stream": "https://video.example/resolved.mp4",
            "audio": "https://audio.example/resolved.m4a",
            "resume_pos": 42.5,
        },
        raising=False,
    )
    monkeypatch.setattr(
        routes.state, "set_now_playing", lambda value: setattr(routes.state, "NOW_PLAYING", value)
    )
    monkeypatch.setattr(
        routes.state,
        "set_session_state",
        lambda value: setattr(routes.state, "SESSION_STATE", value),
    )
    monkeypatch.setattr(
        routes.player,
        "_load_stream_in_existing_mpv",
        lambda stream_url, audio_url=None, start_pos=None: (
            load_calls.append({"stream": stream_url, "audio": audio_url, "start_pos": start_pos})
            or False
        ),
    )
    monkeypatch.setattr(
        routes.player,
        "start_mpv",
        lambda stream_url, audio_url=None, start_pos=None: start_calls.append(
            {"stream": stream_url, "audio": audio_url, "start_pos": start_pos}
        ),
    )
    monkeypatch.setattr(
        routes.player,
        "mpv_set_result",
        lambda prop, value: {"error": "success", "request_id": "resume-ok"},
    )
    monkeypatch.setattr(
        routes.player,
        "play_item",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("resume_session should reuse resolved stream")
        ),
    )

    client = TestClient(create_app(testing=True))
    response = client.post("/resume_session")

    assert response.status_code == 200
    assert response.json()["status"] == "resumed"
    assert load_calls == [
        {
            "stream": "https://video.example/resolved.mp4",
            "audio": "https://audio.example/resolved.m4a",
            "start_pos": 42.5,
        }
    ]
    assert start_calls == [
        {
            "stream": "https://video.example/resolved.mp4",
            "audio": "https://audio.example/resolved.m4a",
            "start_pos": 42.5,
        }
    ]


def test_seek_volume_mute_routes_return_control_ack(monkeypatch) -> None:
    commands: list[list[object]] = []
    set_calls: list[tuple[str, object]] = []
    settings: list[dict[str, object]] = []

    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "_mark_playback_transition", lambda sec=None: None)
    monkeypatch.setattr(routes.player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(routes.player, "mpv_get", lambda prop: 20.0 if prop == "volume" else False)
    monkeypatch.setattr(
        routes.player,
        "mpv_command",
        lambda cmd: commands.append(list(cmd)) or {"error": "success", "request_id": "cmd-ok"},
    )
    monkeypatch.setattr(
        routes.player,
        "mpv_set_result",
        lambda prop, value: (
            set_calls.append((prop, value)) or {"error": "success", "request_id": f"{prop}-ok"}
        ),
    )
    monkeypatch.setattr(
        routes.state, "update_settings", lambda patch: settings.append(dict(patch)) or patch
    )

    client = TestClient(create_app(testing=True))

    seek_response = client.post("/seek", json={"sec": 15})
    seek_abs_response = client.post("/seek_abs", json={"sec": 90})
    volume_response = client.post("/volume", json={"delta": 5})
    mute_response = client.post("/mute", json={"set": True})

    assert seek_response.status_code == 200
    assert seek_abs_response.status_code == 200
    assert volume_response.status_code == 200
    assert mute_response.status_code == 200
    assert commands == [["seek", 15.0, "relative"], ["seek", 90.0, "absolute"]]
    assert ("volume", 25.0) in set_calls
    assert ("mute", True) in set_calls
    assert settings[-1] == {"volume": 25.0}


def test_playback_state_route_reports_closed_stop_hold(monkeypatch) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "Closed"}, raising=False)
    monkeypatch.setattr(
        routes.state, "QUEUE", [{"url": "https://example.com/queued.mp4"}], raising=False
    )
    monkeypatch.setattr(
        routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", routes.time.time() + 3600.0, raising=False
    )
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(
        routes.player,
        "qt_shell_runtime_telemetry",
        lambda **kwargs: {
            "selected": True,
            "available": True,
            "freshness": "fresh",
            "mpv_runtime_playback_active": True,
        },
    )
    monkeypatch.setattr(
        routes.state,
        "update_playback_runtime_state",
        lambda next_state, reason="": {
            "playback_runtime_state": next_state,
            "playback_runtime_state_reason": reason,
        },
    )

    client = TestClient(create_app(testing=True))
    response = client.get("/playback/state")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "closed"
    assert body["playing"] is False
    assert body["transition_in_progress"] is False
    assert body["queue_length"] == 1


@pytest.mark.parametrize(("session_state", "paused"), [("playing", False), ("paused", True)])
def test_playback_state_route_keeps_pending_restore_non_playing(
    monkeypatch, session_state, paused
) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", session_state, raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "Pending restore"}, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "startup_session_restore_pending", lambda: True)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(
        routes.player,
        "qt_shell_runtime_telemetry",
        lambda **kwargs: {"selected": True, "available": False, "freshness": "missing"},
    )

    client = TestClient(create_app(testing=True))
    response = client.get("/playback/state")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == session_state
    assert body["playing"] is False
    assert body["paused"] is paused
    assert body["has_now_playing"] is True


def test_playback_state_route_reports_dead_backend_with_queue_as_runtime_gap(monkeypatch) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "Shared stream"}, raising=False)
    monkeypatch.setattr(
        routes.state, "QUEUE", [{"url": "https://example.com/interrupted.mp4"}], raising=False
    )
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {})
    monkeypatch.setattr(
        routes.player,
        "qt_shell_runtime_telemetry",
        lambda **kwargs: {"selected": True, "available": False, "freshness": "missing"},
    )
    monkeypatch.setattr(
        routes.state,
        "update_playback_runtime_state",
        lambda next_state, reason="": {
            "playback_runtime_state": next_state,
            "playback_runtime_state_reason": reason,
        },
    )

    client = TestClient(create_app(testing=True))
    response = client.get("/playback/state")

    assert response.status_code == 200
    body = response.json()
    assert body["queue_length"] == 1
    assert body["transition_in_progress"] is False
    assert body["playback_runtime_state"] == "degraded"
    assert body["playback_runtime_state_reason"] == "backend_not_ready"


def test_postlive_route_streams_relay_session(monkeypatch) -> None:
    from relaytv_app import postlive_relay

    async def _chunks():
        yield b"mkv-"
        yield b"bytes"

    def fake_aiter_stream(token, chunk_size=65536):
        if token == "tok123":
            return _chunks()
        return None

    monkeypatch.setattr(postlive_relay, "aiter_stream", fake_aiter_stream)

    client = TestClient(create_app(testing=True))
    response = client.get("/postlive/tok123.mkv")

    assert response.status_code == 200
    assert response.headers["content-type"] == "video/x-matroska"
    assert response.content == b"mkv-bytes"


def test_postlive_route_rejects_unknown_or_consumed_tokens(monkeypatch) -> None:
    from relaytv_app import postlive_relay

    # aiter_stream returns None for unknown tokens, closed sessions, and
    # reconnects (the relay is progressive-only and single-reader).
    monkeypatch.setattr(postlive_relay, "aiter_stream", lambda token, chunk_size=65536: None)

    client = TestClient(create_app(testing=True))
    response = client.get("/postlive/nope.mkv")

    assert response.status_code == 404


@pytest.mark.parametrize(
    "replay_url",
    [
        "https://www.youtube.com/watch?v=feiF4mTzfsU",
        "https://youtu.be/feiF4mTzfsU",
    ],
)
def test_play_now_route_does_not_preserve_duplicate_when_replaying_current_item(
    monkeypatch,
    replay_url: str,
) -> None:
    persisted: list[dict] = []
    queued = {"url": "https://www.youtube.com/watch?v=next123", "title": "Next Up"}
    current = {
        "url": "https://www.youtube.com/watch?v=feiF4mTzfsU",
        "title": "Neil deGrasse Tyson | Hot Ones Game Night",
        "provider": "youtube",
    }

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player, "mpv_get", lambda prop: 126.6 if prop == "time-pos" else 1421.0
    )
    monkeypatch.setattr(routes.player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", dict(current), raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [dict(queued)], raising=False)
    monkeypatch.setattr(
        routes.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: None)
    monkeypatch.setattr(routes, "_ui_event_push_queue", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        routes.player,
        "play_item",
        lambda item, **kwargs: {
            "url": item["url"] if isinstance(item, dict) else item,
            "title": current["title"],
            "provider": "youtube",
        },
    )

    client = TestClient(create_app(testing=True))
    response = client.post("/play_now", json={"url": replay_url, "preserve_current": True})

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["preserved"] is None
    assert [item["url"] for item in routes.state.QUEUE] == [queued["url"]]
    assert persisted == []


@pytest.mark.parametrize(
    ("current", "payload"),
    [
        (
            {
                "url": "http://jellyfin.local:8096/Videos/abc123/stream.mkv",
                "title": "Jellyfin Movie",
                "provider": "jellyfin",
                "jellyfin_item_id": "abc-123",
                "history_id": "hist-jf-1",
            },
            {
                "url": "http://jellyfin.local:8096/Videos/abc123/stream.mkv",
                "title": "Jellyfin Movie",
                "preserve_current": True,
            },
        ),
        (
            {
                "url": "https://plex.invalid/item",
                "title": "Plex Episode",
                "provider": "plex",
                "plex_item_id": "9988",
                "history_id": "hist-plex-1",
            },
            {
                "url": "https://plex.invalid/item",
                "title": "Plex Episode",
                "history_id": "hist-plex-1",
                "preserve_current": True,
            },
        ),
        (
            {
                "url": "https://iptv.invalid/src1/ch1",
                "title": "Live Channel",
                "provider": "iptv",
                "iptv_source_id": "src1",
                "iptv_channel_id": "ch1",
                "history_id": "hist-iptv-1",
            },
            {
                "url": "https://iptv.invalid/src1/ch1",
                "title": "Live Channel",
                "preserve_current": True,
            },
        ),
    ],
)
def test_play_now_route_does_not_preserve_provider_item_when_request_omits_provider_ids(
    monkeypatch,
    current: dict,
    payload: dict,
) -> None:
    persisted: list[dict] = []
    queued = {"url": "https://www.youtube.com/watch?v=next123", "title": "Next Up"}

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player, "mpv_get", lambda prop: 120.0 if prop == "time-pos" else 600.0
    )
    monkeypatch.setattr(routes.player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", dict(current), raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [dict(queued)], raising=False)
    monkeypatch.setattr(
        routes.state, "persist_queue_payload", lambda snap: persisted.append(dict(snap))
    )
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: None)
    monkeypatch.setattr(routes, "_ui_event_push_queue", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes.player, "play_item", lambda item, **kwargs: dict(current))

    client = TestClient(create_app(testing=True))
    response = client.post("/play_now", json=payload)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["preserved"] is None
    assert [item["url"] for item in routes.state.QUEUE] == [queued["url"]]
    assert persisted == []


def test_extract_dvr_status_non_live_and_live_boundaries() -> None:
    # Non-live returns None
    assert routes.player.extract_dvr_status({}, is_live=False) is None

    # Live without cache state or pos falls back gracefully
    status = routes.player.extract_dvr_status(None, is_live=True)
    assert status is not None
    assert status["supported"] is True
    assert status["seekable"] is False
    assert status["window_sec"] == 0.0
    assert status["delay_sec"] == 0.0
    assert status["is_at_live"] is True

    # Live with seekable ranges and rewound position
    cache = {
        "seekable-ranges": [
            {"start": 100.0, "end": 250.0},
        ],
        "cache-end": 250.0,
    }
    status_rewound = routes.player.extract_dvr_status(cache, pos=200.0, is_live=True)
    assert status_rewound is not None
    assert status_rewound["seekable"] is True
    assert status_rewound["buffer_start"] == 100.0
    assert status_rewound["buffer_end"] == 250.0
    assert status_rewound["live_edge"] == 250.0
    assert status_rewound["window_sec"] == 150.0
    assert status_rewound["delay_sec"] == 50.0
    assert status_rewound["is_at_live"] is False

    # Live with position near live edge (< 5s delay)
    status_edge = routes.player.extract_dvr_status(cache, pos=248.0, is_live=True)
    assert status_edge is not None
    assert status_edge["delay_sec"] == 2.0
    assert status_edge["is_at_live"] is True


def test_playback_live_route(monkeypatch) -> None:
    commands: list[list[object]] = []
    transitions: list[float | None] = []

    monkeypatch.setattr(routes.player, "_mark_playback_transition", lambda sec=None: transitions.append(sec))
    monkeypatch.setattr(routes.player, "mpv_command", lambda cmd: commands.append(list(cmd)) or {"error": "success", "request_id": "live-ok"})

    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {
        "demuxer-cache-state": {"seekable-ranges": [{"start": 0, "end": 110}]},
    })
    client = TestClient(create_app(testing=True))

    # When not playing, returns 409
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    res_not_playing = client.post("/playback/live")
    assert res_not_playing.status_code == 409

    # When playing, seeks inside the latest decodable cache range
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    res_playing = client.post("/playback/live")
    assert res_playing.status_code == 200
    assert res_playing.json() == {"ok": True, "action": "live", "request_id": "live-ok"}
    assert commands == [["seek", 109.5, "absolute+exact"]]
    assert len(transitions) == 1


def test_seek_abs_with_live_flag(monkeypatch) -> None:
    commands: list[list[object]] = []

    monkeypatch.setattr(routes.player, "_mark_playback_transition", lambda sec=None: None)
    monkeypatch.setattr(routes.player, "mpv_command", lambda cmd: commands.append(list(cmd)) or {"error": "success", "request_id": "seek-ok"})

    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {
        "demuxer-cache-state": {"seekable-ranges": [{"start": 0, "end": 110}]},
    })
    client = TestClient(create_app(testing=True))

    # Explicit live=True seeks to live edge
    res_live = client.post("/seek_abs", json={"live": True})
    assert res_live.status_code == 200
    assert res_live.json() == {"ok": True, "action": "live", "request_id": "seek-ok"}
    assert commands[-1] == ["seek", 109.5, "absolute+exact"]

    # sec=None without live flag also defaults to live edge
    res_none = client.post("/seek_abs", json={})
    assert res_none.status_code == 200
    assert res_none.json() == {"ok": True, "action": "live", "request_id": "seek-ok"}
    assert commands[-1] == ["seek", 109.5, "absolute+exact"]


def test_seek_relative_live_stream_snaps_to_live_edge(monkeypatch) -> None:
    commands: list[list[object]] = []

    monkeypatch.setattr(routes.player, "_mark_playback_transition", lambda sec=None: None)
    monkeypatch.setattr(routes.player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "Live News", "is_live": True}, raising=False)
    monkeypatch.setattr(routes.player, "mpv_command", lambda cmd: commands.append(list(cmd)) or {"error": "success", "request_id": "seek-ok"})

    client = TestClient(create_app(testing=True))

    # Case 1: Delay is 10s, seeking forward 15s (10 <= 15 + 2) -> snaps to live edge
    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda props: {
            "time-pos": 100.0,
            "duration": None,
            "demuxer-cache-state": {"seekable-ranges": [{"start": 0.0, "end": 110.0}]},
        },
    )
    res_snap = client.post("/seek", json={"sec": 15})
    assert res_snap.status_code == 200
    assert res_snap.json() == {"ok": True, "seeked": 15, "action": "live", "request_id": "seek-ok"}
    assert commands[-1] == ["seek", 109.5, "absolute+exact"]

    # Case 2: Delay is 50s, seeking forward 15s (50 > 15 + 2) -> relative seek
    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda props: {
            "time-pos": 60.0,
            "duration": None,
            "demuxer-cache-state": {"seekable-ranges": [{"start": 0.0, "end": 110.0}]},
        },
    )
    res_rel = client.post("/seek", json={"sec": 15})
    assert res_rel.status_code == 200
    assert res_rel.json() == {"ok": True, "seeked": 15, "request_id": "seek-ok"}
    assert commands[-1] == ["seek", 75.0, "absolute+exact"]

    # Case 3: Seeking backward on live stream -> relative seek
    res_back = client.post("/seek", json={"sec": -30})
    assert res_back.status_code == 200
    assert res_back.json() == {"ok": True, "seeked": -30, "request_id": "seek-ok"}
    assert commands[-1] == ["seek", 30.0, "absolute+exact"]


def test_status_and_playback_state_expose_dvr_metadata(monkeypatch) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "Live Stream", "is_live": True}, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "startup_session_restore_pending", lambda: False)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda props: {
            "time-pos": 200.0,
            "duration": None,
            "demuxer-cache-state": {"seekable-ranges": [{"start": 50.0, "end": 250.0}]},
            "volume": 50.0,
            "mute": False,
        },
    )
    monkeypatch.setattr(
        routes.player,
        "qt_shell_runtime_telemetry",
        lambda **kwargs: {"selected": False, "available": False},
    )

    client = TestClient(create_app(testing=True))

    status_res = client.get("/status")
    assert status_res.status_code == 200
    status_body = status_res.json()
    assert "dvr" in status_body
    dvr = status_body["dvr"]
    assert dvr is not None
    assert dvr["seekable"] is True
    assert dvr["buffer_start"] == 50.0
    assert dvr["live_edge"] == 250.0
    assert dvr["window_sec"] == 200.0
    assert dvr["delay_sec"] == 50.0
    assert dvr["is_at_live"] is False

    state_res = client.get("/playback/state")
    assert state_res.status_code == 200
    state_body = state_res.json()
    assert "dvr" in state_body
    assert state_body["dvr"] == dvr


@pytest.mark.parametrize(("position", "paused"), [(295.0, False), (299.0, False), (250.0, True)])
def test_native_qt_playback_state_preserves_dvr_cache_ranges(monkeypatch, position, paused):
    cache = {"seekable-ranges": [{"start": 100.0, "end": 300.0}], "cache-end": 300.0}
    raw = {
        "alive": True,
        "mpv_runtime_time_pos": position,
        "mpv_runtime_duration": 300.0,
        "mpv_runtime_volume": 50.0,
        "mpv_runtime_mute": False,
        "mpv_runtime_paused": paused,
        "mpv_runtime_playback_active": True,
        "mpv_runtime_demuxer_cache_state": cache,
    }
    monkeypatch.setattr(routes.player, "_qt_shell_runtime_read", lambda: (raw, 0.01, "ok"))
    monkeypatch.setattr(routes.player, "_qt_shell_runtime_preferred", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_fd_diagnostics", lambda *a: {})
    monkeypatch.setattr(routes, "_session_playing_fast", lambda: ("playing", True, paused))
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "Live", "is_live": True})
    monkeypatch.setattr(routes.state, "QUEUE", [])
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    ipc_calls = []
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: ipc_calls.append(props) or {})

    client = TestClient(create_app(testing=True))
    response = client.get("/playback/state")

    assert response.status_code == 200
    body = response.json()
    assert body["playback_telemetry_source"] == "qt_runtime"
    assert body["paused"] is paused
    assert ipc_calls == []
    assert body["dvr"] == {
        "supported": True,
        "seekable": True,
        "buffer_start": 100.0,
        "buffer_end": 300.0,
        "live_edge": 300.0,
        "window_sec": 200.0,
        "delay_sec": 300.0 - position,
        "is_at_live": (300.0 - position) < 5.0,
    }

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "startup_session_restore_pending", lambda: False)
    status_response = client.get("/status")
    assert status_response.status_code == 200
    status_body = status_response.json()
    assert status_body["dvr"] == body["dvr"]


def test_subprocess_runtime_requires_live_mpv_ipc_for_demuxer_cache_state(monkeypatch) -> None:
    monkeypatch.setattr(
        routes.player,
        "_qt_shell_runtime_snapshot",
        lambda **kwargs: {"mpv_runtime_sample_detail": "subprocess_runtime"},
    )
    assert routes.player._qt_shell_runtime_requires_live_mpv_ipc(["demuxer-cache-state"]) is True


@pytest.mark.parametrize("provider", ["rtsp", "iptv", "generic", "plex"])
def test_legacy_seek_ignores_tv_only_restrictions(route_app, monkeypatch, provider):
    item = {"provider": provider, "plex_stream_mode": "transcode"}
    monkeypatch.setattr(routes.state, "NOW_PLAYING", item)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "_mark_playback_transition", lambda *a: None)
    monkeypatch.setattr(routes.player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda *a, **kw: {
        "time-pos": 50, "seekable": False,
        "demuxer-cache-state": {"seekable-ranges": [{"start": 10, "end": 110}]},
    })
    commands = []
    monkeypatch.setattr(routes.player, "mpv_command", lambda cmd: commands.append(cmd) or {"error": "success"})
    client = TestClient(route_app)
    assert client.post("/seek_abs", json={"sec": 108}).status_code == 200
    assert client.post("/seek", json={"sec": -10}).status_code == 200
    if provider in {"rtsp", "iptv"}:
        assert client.post("/playback/live").status_code == 200
        assert commands == [["seek", t, "absolute+exact"] for t in (108, 40, 109.5)]
    else:
        assert commands == [["seek", 108, "absolute"], ["seek", -10, "relative"]]
