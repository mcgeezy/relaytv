# SPDX-License-Identifier: GPL-3.0-only
"""TV power shortcuts during queue handoffs and after a resumable Close."""

from concurrent.futures import ThreadPoolExecutor
import threading

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from relaytv_app import player, state
from relaytv_app.main import create_app
from relaytv_app.routes import playback, queue
from test_cec_automation import OFF, assert_unavailable, observe, tv as tv

pytestmark = pytest.mark.native
STANDBY = {"action": "standby", "shortcut": True}


@pytest.fixture
def client(tv, monkeypatch):
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0)
    monkeypatch.setattr(state, "_QUEUE_REVISION", 0)
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue())
    monkeypatch.setattr(player, "_attempt_playlist_next_handoff", lambda **kw: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a, **kw: None)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda **kw: None)
    monkeypatch.setattr(queue, "_ui_event_push_queue", lambda *a, **kw: None)
    observe()
    return TestClient(create_app(testing=True))


@pytest.mark.parametrize(
    "path,body", [("/next", {}), ("/playback/play", {}), ("/queue/play", {"index": 0})]
)
def test_standby_blocked_between_last_dequeue_and_play(client, tv, monkeypatch, path, body):
    state.QUEUE.append({"url": "https://example.invalid/next"})
    entered, release = threading.Event(), threading.Event()
    rollback = []

    def persist(snapshot):
        if snapshot["queue"]:
            rollback.append(player.playback_queue_handoff_active())
        else:
            entered.set()
            assert release.wait(5)

    def fail_play(item, **kwargs):
        assert player.playback_queue_handoff_active()
        raise HTTPException(status_code=503, detail="play failed")

    monkeypatch.setattr(state, "persist_queue_payload", persist)
    monkeypatch.setattr(player, "play_item", fail_play)
    monkeypatch.setattr(queue, "_play_now_queue_item", fail_play)
    with ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, path, json=body)
        try:
            assert entered.wait(3)
            assert not state.QUEUE and not player.playback_any_intent_active()
            assert_unavailable(client.post("/tv/command", json=STANDBY))
            assert not tv.pipe.getvalue()
            assert not request.done() and not rollback
        finally:
            release.set()
        assert request.result(timeout=3).status_code == 503
    assert rollback == [True]
    assert state.QUEUE[0]["url"] == "https://example.invalid/next"
    assert not player.playback_queue_handoff_active()


def test_finishing_next_does_not_clear_overlapping_queue_play(client, tv, monkeypatch):
    state.QUEUE.extend([{"url": "https://example.invalid/a"}, {"url": "https://example.invalid/b"}])
    entered, release = threading.Event(), threading.Event()

    def slow_play(item, **kwargs):
        entered.set()
        assert release.wait(5)
        return {"ok": True}

    monkeypatch.setattr(state, "persist_queue_payload", lambda snapshot: None)
    monkeypatch.setattr(queue, "_play_now_queue_item", slow_play)
    monkeypatch.setattr(player, "play_item", lambda item, **kw: item)
    with ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, "/queue/play", json={"index": 0})
        try:
            assert entered.wait(3)
            assert client.post("/next").is_success
            assert not state.QUEUE
            assert_unavailable(client.post("/tv/command", json=STANDBY))
            assert not tv.pipe.getvalue()
        finally:
            release.set()
        assert request.result(timeout=3).is_success
    assert not player.playback_queue_handoff_active()
    assert client.post("/tv/command", json=STANDBY).is_success
    assert tv.pipe.getvalue() == OFF


def test_close_without_position_retains_closed_item_and_allows_standby(client, tv, monkeypatch):
    state.SESSION_STATE = "playing"
    state.NOW_PLAYING = {
        "provider": "iptv",
        "url": "https://example.invalid/live",
        "iptv_source_id": "source",
        "iptv_channel_id": "channel",
        "closed": False,
    }
    saved = []
    monkeypatch.setattr(state, "SESSION_POSITION", None)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "SESSION_CONTROL_REVISION", 0)
    monkeypatch.setattr(state, "SESSION_PAUSE_REVISION", 0)
    monkeypatch.setattr(
        state, "_persist_session_payload", lambda payload, v: saved.append(payload) or True
    )
    monkeypatch.setattr(player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "mpv_get", lambda prop: None)
    monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
    monkeypatch.setattr(player, "close_postlive_relay_for_item", lambda *a, **kw: None)
    monkeypatch.setattr(playback, "_idle_visual_surface_enabled_for_player", lambda: False)
    monkeypatch.setattr(playback, "_ensure_notification_surface", lambda **kw: None)
    monkeypatch.setattr(playback, "_jellyfin_emit_stopped_hint", lambda *a: None)

    response = client.post("/close")
    assert response.is_success and response.json()["resume_available"]
    assert response.json()["position"] is None and state.SESSION_POSITION is None
    assert state.SESSION_STATE == "closed" and state.NOW_PLAYING["closed"] is True
    assert "resume_pos" not in state.NOW_PLAYING
    assert saved[0]["now_playing"]["closed"] is True
    retained = dict(state.NOW_PLAYING)
    assert client.post("/tv/command", json=STANDBY).is_success
    assert tv.pipe.getvalue() == OFF
    assert state.NOW_PLAYING == retained

    def resume(item, **kwargs):
        assert item["iptv_channel_id"] == "channel"
        assert kwargs["mode"] == "resume" and kwargs.get("start_pos") is None
        return item

    monkeypatch.setattr(player, "play_item", resume)
    assert client.post("/resume_session").is_success
    assert state.SESSION_STATE == "playing" and state.NOW_PLAYING["closed"] is False
