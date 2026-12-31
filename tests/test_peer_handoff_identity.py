# SPDX-License-Identifier: GPL-3.0-only
"""Tests for server-side expected playback identity validation during peer handoff."""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from relaytv_app import peers, playback_service
from relaytv_app.main import create_app


@pytest.fixture
def client():
    with TestClient(create_app(testing=True)) as test_client:
        yield test_client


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
