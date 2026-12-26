# SPDX-License-Identifier: GPL-3.0-only
import stat
import threading

from fastapi import HTTPException
from fastapi.testclient import TestClient

from relaytv_app import routes, state
from relaytv_app.config import runtime_config
from relaytv_app.main import create_app
from relaytv_app.routes import queue as queue_routes


def _client_with_queue_patches(monkeypatch):
    events: list[dict[str, object]] = []
    prime_calls: list[bool] = []

    monkeypatch.setattr(routes.state, "QUEUE", routes.state._RevisionedQueue(), raising=False)
    monkeypatch.setattr(routes.state, "HISTORY", [], raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.state, "persist_history", lambda: None)
    monkeypatch.setattr(routes.state, "persist_queue_payload", lambda payload: None)
    monkeypatch.setattr(
        routes,
        "_smart_item_from_url",
        lambda url, **kwargs: {
            "url": str(url),
            "title": str(url).rsplit("/", 1)[-1],
            "lightweight": bool(kwargs.get("lightweight")),
        },
    )
    monkeypatch.setattr(routes.player, "prefetch_queue_item_stream", lambda item: None)
    monkeypatch.setattr(
        routes.player,
        "prime_mpv_up_next_from_queue",
        lambda force=True: prime_calls.append(bool(force)),
    )
    monkeypatch.setattr(routes, "_push_queue_added_toast_async", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        routes,
        "_ui_event_push_queue",
        lambda action, **payload: events.append({"action": action, **payload}),
    )
    return TestClient(create_app(testing=True)), events, prime_calls


def test_queue_add_aliases_are_equivalent(monkeypatch) -> None:
    client, events, prime_calls = _client_with_queue_patches(monkeypatch)
    aliases = ["/enqueue", "/queue/add", "/api/queue/add", "/v1/queue/add"]

    for index, path in enumerate(aliases, start=1):
        response = client.post(path, json={"url": f"https://example.com/{index}.mp4"})

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "queued"
        assert body["queue_length"] == index
        assert body["item"]["url"] == f"https://example.com/{index}.mp4"
        assert body["item"]["lightweight"] is True

    assert [item["url"] for item in routes.state.QUEUE] == [
        "https://example.com/1.mp4",
        "https://example.com/2.mp4",
        "https://example.com/3.mp4",
        "https://example.com/4.mp4",
    ]
    assert [event["action"] for event in events] == ["add", "add", "add", "add"]
    assert prime_calls == [True, True, True, True]


def test_queue_remove_move_dedupe_and_clear(monkeypatch) -> None:
    client, events, prime_calls = _client_with_queue_patches(monkeypatch)
    routes.state.QUEUE[:] = [
        {"url": "https://example.com/a.mp4", "title": "A"},
        {"url": "https://example.com/b.mp4", "title": "B"},
        {"url": "https://example.com/c.mp4", "title": "C"},
    ]

    removed = client.post("/queue/remove", json={"index": 1})
    assert removed.status_code == 200
    assert removed.json()["removed"]["url"] == "https://example.com/b.mp4"
    assert [item["url"] for item in routes.state.QUEUE] == [
        "https://example.com/a.mp4",
        "https://example.com/c.mp4",
    ]

    moved = client.post("/queue/move", json={"from_index": 1, "to_index": 0})
    assert moved.status_code == 200
    assert [item["url"] for item in moved.json()["queue"]] == [
        "https://example.com/c.mp4",
        "https://example.com/a.mp4",
    ]

    routes.state.QUEUE.append({"url": "https://example.com/a.mp4", "title": "A duplicate"})
    deduped = client.post("/queue/dedupe")
    assert deduped.status_code == 200
    assert deduped.json()["changed"] is True
    assert deduped.json()["removed_count"] == 1
    assert [item["url"] for item in deduped.json()["queue"]] == [
        "https://example.com/c.mp4",
        "https://example.com/a.mp4",
    ]

    cleared = client.post("/clear")
    assert cleared.status_code == 200
    assert cleared.json() == {"status": "cleared"}
    assert routes.state.QUEUE == []

    assert [event["action"] for event in events] == ["remove", "move", "dedupe", "clear"]
    assert prime_calls == [True, True, True, True]


def test_queue_routes_publish_only_after_releasing_queue_lock(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    observed: list[bool] = []

    def _persist(_payload):
        acquired = routes.state.QUEUE_LOCK.acquire(blocking=False)
        observed.append(acquired)
        if acquired:
            routes.state.QUEUE_LOCK.release()

    monkeypatch.setattr(routes.state, "persist_queue_payload", _persist)
    routes.state.QUEUE[:] = [
        {"url": "https://example.com/a.mp4", "title": "A"},
        {"url": "https://example.com/b.mp4", "title": "B"},
    ]

    assert client.post("/queue/move", json={"from_index": 1, "to_index": 0}).status_code == 200
    routes.state.QUEUE.append({"url": "https://example.com/a.mp4", "title": "duplicate"})
    assert client.post("/queue/dedupe").status_code == 200

    assert observed == [True, True]


def test_queue_and_history_read_shapes(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    routes.state.NOW_PLAYING = {"url": "https://example.com/now.mp4", "title": "Now"}
    routes.state.QUEUE[:] = [{"url": "https://example.com/queued.mp4", "title": "Queued"}]
    routes.state.HISTORY[:] = [{"url": "https://example.com/history.mp4", "title": "History"}]

    queue_response = client.get("/queue")
    assert queue_response.status_code == 200
    queue_body = queue_response.json()
    queue_id = queue_body["queue"][0].pop("queue_id")
    assert len(queue_id) == 32
    assert queue_body == {
        "now_playing": {"url": "https://example.com/now.mp4", "title": "Now"},
        "queue": [{"url": "https://example.com/queued.mp4", "title": "Queued"}],
        "queue_length": 1,
    }

    history_response = client.get("/history")
    assert history_response.status_code == 200
    history_body = history_response.json()
    assert history_body["history"] == [
        {"url": "https://example.com/history.mp4", "title": "History"}
    ]
    assert history_body["history_length"] == 1
    assert history_body["limit"] == routes.state.HISTORY_LIMIT


def test_stable_queue_id_prevents_delayed_remove_from_sliding(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    routes.state.QUEUE.extend(
        [
            {"url": "https://example.com/a.mp4", "title": "A"},
            {"url": "https://example.com/b.mp4", "title": "B"},
            {"url": "https://example.com/c.mp4", "title": "C"},
        ]
    )
    queue = client.get("/queue").json()["queue"]
    target_id = queue[1]["queue_id"]

    # Model auto-next or another client changing the queue during the undo
    # window. The stale index now points at C, but the id still names B.
    with routes.state.QUEUE_LOCK:
        routes.state.QUEUE.pop(0)
    response = client.post("/queue/remove", json={"index": 1, "queue_id": target_id})

    assert response.status_code == 200
    assert response.json()["removed"]["title"] == "B"
    assert [item["title"] for item in routes.state.QUEUE] == ["C"]


def test_queue_id_survives_persistence_normalization() -> None:
    item = {"url": "https://example.com/a.mp4", "title": "A"}
    queue_id = routes.state.queue_item_id(item, create=True)

    persisted = routes.state._persistable_queue_item(item)
    loaded = routes.state._load_persisted_queue_item(persisted)

    assert routes.state.queue_item_id(loaded) == queue_id
    assert routes.state.QUEUE_ITEM_ID_KEY not in routes.state._persistable_history_item(item)


def test_duplicate_queue_instances_receive_distinct_ids() -> None:
    item = {"url": "https://example.com/a.mp4", "title": "A"}
    items = [item, item]

    routes.state.ensure_queue_item_ids(items)

    assert items[0] is not items[1]
    assert routes.state.queue_item_id(items[0]) != routes.state.queue_item_id(items[1])


def test_unknown_queue_id_fails_closed_instead_of_using_stale_index(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    routes.state.QUEUE.extend(
        [
            {"url": "https://example.com/a.mp4", "title": "A"},
            {"url": "https://example.com/b.mp4", "title": "B"},
        ]
    )

    response = client.post("/queue/play", json={"index": 0, "queue_id": "0" * 32})

    assert response.status_code == 409
    assert [item["title"] for item in routes.state.QUEUE] == ["A", "B"]


def test_stable_queue_ids_keep_drag_targets_after_external_insert(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    routes.state.QUEUE.extend(
        [
            {"url": "https://example.com/a.mp4", "title": "A"},
            {"url": "https://example.com/b.mp4", "title": "B"},
            {"url": "https://example.com/c.mp4", "title": "C"},
        ]
    )
    queue = client.get("/queue").json()["queue"]
    source_id = queue[2]["queue_id"]
    target_id = queue[1]["queue_id"]
    with routes.state.QUEUE_LOCK:
        routes.state.QUEUE.insert(0, {"url": "https://example.com/x.mp4", "title": "X"})

    response = client.post(
        "/queue/move",
        json={
            "from_index": 2,
            "to_index": 1,
            "queue_id": source_id,
            "to_queue_id": target_id,
        },
    )

    assert response.status_code == 200
    assert [item["title"] for item in routes.state.QUEUE] == ["X", "A", "C", "B"]


def test_history_clear_and_play_delegate_to_play_now(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    play_now_requests: list[object] = []
    routes.state.HISTORY[:] = [
        {
            "url": "https://example.com/history.mp4",
            "title": "History Item",
            "thumbnail": "https://example.com/history.jpg",
            "thumbnail_local": "/thumbs/history.jpg",
            "channel": "History Channel",
            "resume_pos": 12.5,
            "history_id": "hist-1",
            "_resolved_source_url": "https://example.com/watch",
            "_resolved_stream": "https://cdn.example.com/history.mp4",
            "_resolved_audio": "https://cdn.example.com/history.m4a",
            "_resolved_at": 1234.5,
        }
    ]
    monkeypatch.setattr(
        routes,
        "play_now",
        lambda req: (
            play_now_requests.append(req)
            or {"ok": True, "action": "played", "url": req.url, "resume_pos": req.resume_pos}
        ),
    )

    played = client.post("/history/play", json={"index": 0})
    assert played.status_code == 200
    assert played.json() == {
        "ok": True,
        "action": "played",
        "url": "https://example.com/history.mp4",
        "resume_pos": 12.5,
    }
    assert len(play_now_requests) == 1
    req = play_now_requests[0]
    assert req.url == "https://example.com/history.mp4"
    assert req.preserve_current is True
    assert req.reason == "history"
    assert req.title == "History Item"
    assert req.thumbnail == "https://example.com/history.jpg"
    assert req.thumbnail_local == "/thumbs/history.jpg"
    assert req.channel == "History Channel"
    assert req.resume_pos == 12.5
    assert req.history_id == "hist-1"
    assert req.resolved_source_url == "https://example.com/watch"
    assert req.resolved_stream == "https://cdn.example.com/history.mp4"
    assert req.resolved_audio == "https://cdn.example.com/history.m4a"
    assert req.resolved_at == 1234.5

    cleared = client.post("/history/clear")
    assert cleared.status_code == 200
    assert cleared.json() == {"status": "cleared"}


def _seed_playable_queue() -> list[dict[str, object]]:
    items: list[dict[str, object]] = [
        {"url": "https://example.com/a.mp4", "title": "A"},
        {
            "url": "https://example.com/b.mp4",
            "title": "B",
            "thumbnail": "https://example.com/b.jpg",
            "resume_pos": 8.5,
            "history_id": "hist-b",
            "_resolved_source_url": "https://example.com/watch-b",
            "_resolved_stream": "https://cdn.example.com/b.mp4",
            "_resolved_audio": "https://cdn.example.com/b.m4a",
            "_resolved_at": 99.5,
        },
        {"url": "https://example.com/c.mp4", "title": "C"},
    ]
    routes.state.QUEUE[:] = items
    return items


def test_queue_play_delegates_and_consumes_item(monkeypatch) -> None:
    client, events, _ = _client_with_queue_patches(monkeypatch)
    _seed_playable_queue()
    play_now_calls: list[tuple[dict[str, object], dict[str, object]]] = []
    monkeypatch.setattr(
        routes,
        "_play_now_item",
        lambda item, **kwargs: (
            play_now_calls.append((item, kwargs))
            or {"ok": True, "action": "played", "url": item["url"]}
        ),
    )

    played = client.post("/queue/play", json={"index": 1})

    assert played.status_code == 200
    assert played.json()["ok"] is True
    assert [item["url"] for item in played.json()["queue"]] == [
        "https://example.com/a.mp4",
        "https://example.com/c.mp4",
    ]
    assert played.json()["queue_length"] == 2
    assert [item["url"] for item in routes.state.QUEUE] == [
        "https://example.com/a.mp4",
        "https://example.com/c.mp4",
    ]
    assert len(play_now_calls) == 1
    item, kwargs = play_now_calls[0]
    assert item == {
        "url": "https://example.com/b.mp4",
        "title": "B",
        "thumbnail": "https://example.com/b.jpg",
        "resume_pos": 8.5,
        "history_id": "hist-b",
        "_resolved_source_url": "https://example.com/watch-b",
        "_resolved_stream": "https://cdn.example.com/b.mp4",
        "_resolved_audio": "https://cdn.example.com/b.m4a",
        "_resolved_at": 99.5,
    }
    assert kwargs == {
        "request_url": "https://example.com/b.mp4",
        "preserve_current": True,
        "reason": "queue_play",
        "title_hint": "B",
        "resume_pos": 8.5,
        "raise_on_superseded": True,
    }
    assert [event["action"] for event in events] == ["remove"]
    assert events[0]["queue_length"] == 2


def test_queue_play_preserves_opaque_provider_metadata(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    queued = {
        "url": "https://iptv.invalid/source-1/channel-1",
        "title": "News",
        "provider": "iptv",
        "iptv_source_id": "source-1",
        "iptv_channel_id": "channel-1",
    }
    routes.state.QUEUE[:] = [queued]
    played: list[dict[str, object]] = []

    monkeypatch.setattr(routes.playback_service, "suppress_auto_next", lambda _seconds: None)
    monkeypatch.setattr(routes.playback_service, "preserve_current_to_queue_front", lambda: None)
    monkeypatch.setattr(
        routes.playback_service,
        "play_now",
        lambda item, **_kwargs: played.append(item) or {"url": item["url"], "title": item["title"]},
    )
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **_kwargs: None)

    response = client.post("/queue/play", json={"index": 0})

    assert response.status_code == 200
    assert played == [
        {key: value for key, value in queued.items() if key != routes.state.QUEUE_ITEM_ID_KEY}
    ]
    assert len(routes.state.queue_item_id(queued)) == 32
    assert played[0]["provider"] == "iptv"
    assert played[0]["iptv_source_id"] == "source-1"
    assert played[0]["iptv_channel_id"] == "channel-1"
    assert routes.state.QUEUE == []


def test_queue_play_restores_item_when_play_fails(monkeypatch) -> None:
    client, events, _ = _client_with_queue_patches(monkeypatch)
    _seed_playable_queue()

    def _failing_play_now(_item, **_kwargs):
        raise HTTPException(status_code=400, detail="cannot resolve media")

    monkeypatch.setattr(routes, "_play_now_item", _failing_play_now)

    response = client.post("/queue/play", json={"index": 1})

    assert response.status_code == 400
    assert response.json()["detail"] == "cannot resolve media"
    # The failed play must not consume the item: original order is restored.
    assert [item["url"] for item in routes.state.QUEUE] == [
        "https://example.com/a.mp4",
        "https://example.com/b.mp4",
        "https://example.com/c.mp4",
    ]
    assert [event["action"] for event in events] == ["add"]
    assert events[0]["queue_length"] == 3


def test_failed_queue_play_allows_its_own_preserve_rollback(monkeypatch) -> None:
    client, events, _ = _client_with_queue_patches(monkeypatch)
    routes.state.QUEUE.append({"url": "https://example.com/selected.mp4", "title": "Selected"})

    def _failing_play_now(_item, **_kwargs):
        preserved = {"url": "https://example.com/current.mp4", "title": "Current"}
        with routes.state.QUEUE_LOCK:
            routes.state.QUEUE.insert(0, preserved)
            routes.state.QUEUE.pop(0)
        raise HTTPException(status_code=400, detail="cannot resolve media")

    monkeypatch.setattr(routes, "_play_now_item", _failing_play_now)

    response = client.post("/queue/play", json={"index": 0})

    assert response.status_code == 400
    assert [item["title"] for item in routes.state.QUEUE] == ["Selected"]
    assert [event["action"] for event in events] == ["add"]


def test_failed_queue_play_does_not_undo_newer_clear(monkeypatch) -> None:
    client, events, _ = _client_with_queue_patches(monkeypatch)
    routes.state.QUEUE.append({"url": "https://example.com/a.mp4", "title": "A"})
    play_entered = threading.Event()
    release_play = threading.Event()
    result: list[object] = []

    def _failing_play_now(_item, **_kwargs):
        play_entered.set()
        assert release_play.wait(2.0)
        raise HTTPException(status_code=400, detail="cannot resolve media")

    monkeypatch.setattr(routes, "_play_now_item", _failing_play_now)

    worker = threading.Thread(
        target=lambda: result.append(client.post("/queue/play", json={"index": 0})),
        daemon=True,
    )
    worker.start()
    assert play_entered.wait(2.0)

    cleared = client.post("/clear")
    release_play.set()
    worker.join(2.0)

    assert not worker.is_alive()
    assert cleared.status_code == 200
    assert result and result[0].status_code == 400
    assert routes.state.QUEUE == []
    assert [event["action"] for event in events] == ["clear"]


def test_queue_play_validates_index_and_item(monkeypatch) -> None:
    client, events, _ = _client_with_queue_patches(monkeypatch)
    routes.state.QUEUE[:] = [
        {"url": "https://example.com/a.mp4", "title": "A"},
        {"title": "no url"},
    ]

    assert client.post("/queue/play", json={"index": 5}).status_code == 400
    assert client.post("/queue/play", json={"index": -1}).status_code == 400
    missing_url = client.post("/queue/play", json={"index": 1})
    assert missing_url.status_code == 400
    assert missing_url.json()["detail"] == "queue item missing url"
    # A rejected item must stay where it was.
    assert len(routes.state.QUEUE) == 2
    assert routes.state.QUEUE[1]["title"] == "no url"
    assert len(routes.state.queue_item_id(routes.state.QUEUE[1])) == 32
    assert events == []
    assert routes.state.HISTORY == []


def test_history_replay_keeps_credentials_after_disk_reload(monkeypatch, tmp_path):
    url = "https://user:password@media.invalid/movie.mp4?token=replay-secret"
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(state, "HISTORY_STATE_FILE", "history.json")
    monkeypatch.setattr(state, "QUEUE_STATE_FILE", "queue.json")
    monkeypatch.setattr(state, "HISTORY", [{"url": url, "title": "Movie"}])
    state.persist_history()
    assert stat.S_IMODE((tmp_path / "history.json").stat().st_mode) == 0o600
    state.HISTORY.clear()
    state._load_persisted_state()
    replayed = []

    def play(payload):
        replayed.append(payload["url"])
        return {"ok": True}

    monkeypatch.setattr(queue_routes, "_play_now_from_history", play)
    monkeypatch.setenv("RELAYTV_API_TOKEN", "")
    runtime_config.refresh_from_env()
    client = TestClient(create_app(testing=True))
    public = client.get("/history")
    assert public.status_code == 200
    assert "replay-secret" not in public.text
    assert "password" not in public.text
    assert client.post("/history/play", json={"index": 0}).status_code == 200
    assert replayed == [url]


def _history_entry(hid: str, url: str) -> dict[str, object]:
    return {"url": url, "title": hid, "history_id": hid}


def test_history_public_payload_exposes_history_id(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    routes.state.HISTORY[:] = [_history_entry("hist-a", "https://example.com/a.mp4")]

    assert client.get("/history").json()["history"][0]["history_id"] == "hist-a"


def _plex_history_entry():
    return {
        "history_id": "hist-plex",
        "provider": "plex",
        "url": "https://plex.invalid/item",
        "title": "Movie",
        "plex_item_id": "opaque-movie",
        "plex_part_id": "opaque-part",
        "year": 2026,
        "duration_sec": 8736.292,
        "plex_video_height": 1080,
        "resume_pos": 42,
    }


def test_history_requeue_keeps_plex_reference_and_metadata(monkeypatch):
    client, _, _ = _client_with_queue_patches(monkeypatch)
    state.HISTORY.append(_plex_history_entry())

    response = client.post("/history/requeue", json={"history_id": "hist-plex"})

    assert response.status_code == 200
    assert _plex_history_entry().items() <= state.QUEUE[0].items()
    assert response.json()["item"]["plex_video_height"] == 1080
    assert state.HISTORY == [_plex_history_entry()]


def test_history_play_keeps_plex_reference_and_resume_point(monkeypatch):
    client, _, _ = _client_with_queue_patches(monkeypatch)
    state.HISTORY.append(_plex_history_entry())
    played = []

    def play(item, **kwargs):
        played.append((item, kwargs["start_pos"]))
        return item

    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kw: None)
    monkeypatch.setattr(queue_routes.playback_service, "play_now", play)
    monkeypatch.setattr(queue_routes.playback_service, "suppress_auto_next", lambda *_: None)
    response = client.post("/history/play", json={"history_id": "hist-plex"})

    assert response.status_code == 200
    assert played == [(_plex_history_entry(), 42.0)]


def test_history_requeue_by_id_survives_insertion(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    routes.state.HISTORY[:] = [_history_entry("hist-a", "https://example.com/a.mp4")]
    rendered_index = 0
    # A second client starts C: it is inserted at the front, shifting A to 1.
    routes.state.HISTORY.insert(0, _history_entry("hist-c", "https://example.com/c.mp4"))

    response = client.post(
        "/history/requeue", json={"history_id": "hist-a", "index": rendered_index}
    )

    assert response.status_code == 200
    assert routes.state.QUEUE[0]["url"] == "https://example.com/a.mp4"


def test_history_requeue_stale_id_conflicts_without_index_fallback(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    routes.state.HISTORY[:] = [_history_entry("hist-c", "https://example.com/c.mp4")]

    response = client.post("/history/requeue", json={"history_id": "hist-a", "index": 0})

    assert response.status_code == 409
    assert len(routes.state.QUEUE) == 0


def test_history_play_by_id_survives_insertion_and_stale_id_conflicts(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    played: list[object] = []
    monkeypatch.setattr(
        routes, "play_now", lambda req: played.append(req) or {"ok": True}
    )
    routes.state.HISTORY[:] = [
        _history_entry("hist-c", "https://example.com/c.mp4"),
        _history_entry("hist-a", "https://example.com/a.mp4"),
    ]

    assert client.post("/history/play", json={"history_id": "hist-a", "index": 0}).status_code == 200
    assert played[-1].url == "https://example.com/a.mp4"
    assert played[-1].history_id == "hist-a"

    del routes.state.HISTORY[1]  # A deleted/evicted while the dialog was open
    before = len(played)
    response = client.post("/history/play", json={"history_id": "hist-a", "index": 0})
    assert response.status_code == 409
    assert len(played) == before


def test_history_requests_need_id_or_index(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    routes.state.HISTORY[:] = [_history_entry("hist-a", "https://example.com/a.mp4")]

    assert client.post("/history/requeue", json={}).status_code == 400
    assert client.post("/history/play", json={}).status_code == 400
    # Legacy index-only clients keep working.
    assert client.post("/history/requeue", json={"index": 0}).status_code == 200


def _jf(server: str, iid: str, **extra) -> dict[str, object]:
    return {
        "provider": "jellyfin",
        "jellyfin_item_id": iid,
        "browse_server_id": server,
        "url": f"https://jellyfin.invalid/{server}/{iid}",
        "title": iid,
        **extra,
    }


def test_queue_dedupe_scopes_jellyfin_identity_by_server(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    routes.state.QUEUE[:] = [
        _jf("srv-a", "ABCD-1234"),
        _jf("srv-b", "abcd1234"),  # same raw id, different server: keep
        _jf("srv-a", "abcd1234"),  # same server, same id: duplicate
        _jf("srv-b", "abcd1234", jellyfin_media_source_id="ms2"),  # other version: keep
    ]

    body = client.post("/queue/dedupe").json()

    assert body["removed_count"] == 1
    assert [(i["browse_server_id"], i.get("jellyfin_media_source_id")) for i in routes.state.QUEUE] == [
        ("srv-a", None),
        ("srv-b", None),
        ("srv-b", "ms2"),
    ]


def test_queue_dedupe_distinguishes_servers_by_real_url_host(monkeypatch) -> None:
    client, _, _ = _client_with_queue_patches(monkeypatch)
    one = {"provider": "jellyfin", "jellyfin_item_id": "x1", "url": "http://one.lan:8096/Videos/x1/stream"}
    two = {"provider": "jellyfin", "jellyfin_item_id": "x1", "url": "http://two.lan:8096/Videos/x1/stream"}
    routes.state.QUEUE[:] = [one, two, dict(one)]

    assert client.post("/queue/dedupe").json()["removed_count"] == 1
    assert len(routes.state.QUEUE) == 2


def test_legacy_history_entries_acquire_stable_ids_on_load(monkeypatch) -> None:
    from relaytv_app import state, thumb_cache

    monkeypatch.setattr(thumb_cache, "sync_local_thumbnail", lambda item: None)
    legacy = {"url": "https://example.com/legacy.mp4", "title": "Legacy"}
    first = state._load_persisted_history_item(legacy)
    second = state._load_persisted_history_item(legacy)
    assert first["history_id"] and first["history_id"] != second["history_id"]
    saved = state._persistable_history_item(first)
    assert state._load_persisted_history_item(saved)["history_id"] == first["history_id"]


def test_queue_toast_thread_failure_does_not_wait_on_request_thread(monkeypatch):
    from importlib import import_module

    overlay = import_module("relaytv_app.routes.overlay")
    client, *_ = _client_with_queue_patches(monkeypatch)
    monkeypatch.setattr(routes, "_push_queue_added_toast_async", overlay._push_queue_added_toast_async)
    called = []
    monkeypatch.setattr(routes, "_push_queue_added_toast", lambda *args: called.append(args))
    start = threading.Thread.start

    def fail_toast_only(thread):
        if thread.name == "relaytv-queue-toast":
            raise RuntimeError("cannot start toast")
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_toast_only)
    response = client.post("/queue/add", json={"url": "https://example.com/movie.mp4"})
    assert response.status_code == 200 and response.json()["queue_length"] == 1
    assert not called
