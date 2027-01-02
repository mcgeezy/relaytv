# SPDX-License-Identifier: GPL-3.0-only
"""Tests for server-side expected playback identity validation during peer handoff."""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from relaytv_app import peers, playback_service, public_media, state, upload_store
from relaytv_app.main import create_app


@pytest.fixture
def client():
    return TestClient(create_app(testing=True))


@pytest.mark.parametrize("changed", ["url", "provider", "queue_id", None])
def test_handoff_checks_displayed_playback_before_transfer(client, monkeypatch, changed):
    item = {"url": "https://example.test/a", "provider": "YouTube", "queue_id": "a"}
    monkeypatch.setattr(playback_service, "handoff_snapshot", lambda: {"item": item})
    transfer = Mock(return_value=({"status": "handed_off"}, []))
    stop = Mock(return_value=True)
    monkeypatch.setattr(peers, "handoff_playback", transfer)
    monkeypatch.setattr(playback_service, "complete_peer_handoff", stop)
    body = {"expected_url": item["url"], "expected_provider": "youtube", "expected_queue_id": "a"}
    if changed:
        item[changed] = "other"
    response = client.post("/peers/bedroom/handoff", json=body)
    if changed:
        assert response.status_code == 409
        transfer.assert_not_called()
        stop.assert_not_called()
    else:
        assert response.status_code == 200
        transfer.assert_called_once()
        stop.assert_called_once()


@pytest.mark.parametrize(
    "expected, status",
    [
        ({"expected_provider": "  YOUTUBE  "}, 200),
        ({"expected_queue_id": "  AbC  "}, 200),
        ({"expected_url": None, "expected_provider": None, "expected_queue_id": None}, 200),
        ({"expected_provider": ""}, 409),
        ({"expected_queue_id": ""}, 409),
        ({"expected_queue_id": "abc"}, 409),
        ({"expected_url": ""}, 409),
        ({"expected_url": " https://example.test/a "}, 409),
    ],
)
def test_handoff_normalizes_only_supplied_provider_and_queue_id(
    client, monkeypatch, expected, status
):
    item = {"url": "https://example.test/a", "provider": " YouTube ", "queue_id": " AbC "}
    monkeypatch.setattr(playback_service, "handoff_snapshot", lambda: {"item": item})
    transfer = Mock(return_value=({"status": "handed_off"}, []))
    monkeypatch.setattr(peers, "handoff_playback", transfer)
    response = client.post("/peers/bedroom/handoff", json={"keep_local": True, **expected})
    assert response.status_code == status
    assert transfer.called is (status == 200)


@pytest.mark.parametrize(
    "raw_item, wrong_url",
    [
        (
            {
                "url": (
                    "http://10.55.55.2:8096/Videos/item1/stream"
                    "?static=true&mediaSourceId=item1&api_key=secret-token"
                ),
                "provider": "jellyfin",
                "queue_id": "q1",
            },
            "http://10.55.55.2:8096/Videos/item2/stream?static=true&mediaSourceId=item2",
        ),
        (
            {
                "url": "http://127.0.0.1:8787/youtube-stream/tok123",
                "_resolved_source_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "provider": "youtube",
                "queue_id": "q2",
            },
            "https://www.youtube.com/watch?v=othervideo",
        ),
        (
            {
                "url": "https://cdn.example.test/video.mp4?quality=1080&token=abc&sig=xyz",
                "provider": "other",
            },
            "https://cdn.example.test/other.mp4?quality=1080",
        ),
    ],
)
def test_handoff_accepts_sanitized_public_url_from_status(
    client, monkeypatch, raw_item, wrong_url
):
    public = public_media.public_media_item(raw_item)
    assert public["url"] != raw_item["url"]
    monkeypatch.setattr(playback_service, "handoff_snapshot", lambda: {"item": dict(raw_item)})
    transfer = Mock(return_value=({"status": "handed_off"}, []))
    monkeypatch.setattr(peers, "handoff_playback", transfer)

    body = {
        "keep_local": True,
        "expected_url": public["url"],
        "expected_provider": public["provider"],
    }
    if public.get("queue_id"):
        body["expected_queue_id"] = public["queue_id"]

    ok = client.post("/peers/mark-pc/handoff", json=body)
    assert ok.status_code == 200
    assert transfer.call_count == 1

    mismatch = client.post("/peers/mark-pc/handoff", json={**body, "expected_url": wrong_url})
    assert mismatch.status_code == 409
    assert transfer.call_count == 1


def test_handoff_accepts_upload_annotated_provider(client, monkeypatch):
    raw_item = {"url": "/uploads/u123/file.mp4", "upload_id": "u123"}
    monkeypatch.setattr(
        upload_store,
        "annotate_item",
        lambda item: {**item, "provider": "upload"} if isinstance(item, dict) else item,
    )
    monkeypatch.setattr(playback_service, "handoff_snapshot", lambda: {"item": dict(raw_item)})
    transfer = Mock(return_value=({"status": "handed_off"}, []))
    monkeypatch.setattr(peers, "handoff_playback", transfer)

    ok = client.post(
        "/peers/nuc/handoff",
        json={"keep_local": True, "expected_url": raw_item["url"], "expected_provider": "upload"},
    )
    assert ok.status_code == 200
    assert transfer.call_count == 1

    empty_provider = client.post(
        "/peers/nuc/handoff",
        json={"keep_local": True, "expected_url": raw_item["url"], "expected_provider": ""},
    )
    assert empty_provider.status_code == 409
    assert transfer.call_count == 1


def test_handoff_matches_live_status_now_playing_end_to_end(client, monkeypatch):
    raw_now = {
        "url": "http://10.55.55.2:8096/Videos/abc/stream?static=true&api_key=secret-key",
        "provider": "jellyfin",
        "title": "Episode 1",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(raw_now))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(
        playback_service,
        "reconcile_status_session",
        lambda **_kw: ("playing", dict(raw_now), True, False),
    )
    monkeypatch.setattr(playback_service, "handoff_snapshot", lambda: {"item": dict(raw_now)})
    transfer = Mock(return_value=({"status": "handed_off"}, []))
    monkeypatch.setattr(peers, "handoff_playback", transfer)

    status_resp = client.get("/status")
    assert status_resp.status_code == 200
    displayed = status_resp.json()["now_playing"]
    assert "api_key" not in displayed["url"]

    handoff_resp = client.post(
        "/peers/mark-pc/handoff",
        json={
            "keep_local": True,
            "expected_url": displayed["url"],
            "expected_provider": displayed["provider"],
        },
    )
    assert handoff_resp.status_code == 200
    assert transfer.call_count == 1
