# SPDX-License-Identifier: GPL-3.0-only
"""The DRM idle code links to the remote without carrying credentials."""

import pytest
import qrcode
from fastapi.testclient import TestClient

from relaytv_app import device_identity, drm_idle_qr, player, state
from relaytv_app.main import create_app


@pytest.mark.parametrize(
    ("host", "target", "requested", "size"),
    [
        ("192.168.1.23", "192.168.1.23", 168, 168),
        ("::ffff:192.168.1.23", "192.168.1.23", 168, 168),
        ("[2001:db8::5]", "[2001:db8::5]", 640, 280),
        ("2001:db8::5", "[2001:db8::5]", 2, 96),
    ],
)
def test_idle_code_matches_remote(monkeypatch, host, target, requested, size):
    monkeypatch.setenv("RELAYTV_PORT", "7777")
    monkeypatch.setenv("RELAYTV_API_TOKEN", "test-only")
    monkeypatch.setattr(device_identity, "local_ipv4", lambda **kwargs: host)
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "idle_notifications_enabled": False,
            "idle_qr_size": requested,
        },
    )
    expected = qrcode.QRCode(border=4)
    expected.add_data(f"http://{target}:7777/ui")
    expected.make(fit=True)
    result = drm_idle_qr.payload()
    assert result["size"] == size
    assert [[bit == "1" for bit in row] for row in result["rows"]] == expected.get_matrix()


@pytest.mark.parametrize(
    "host",
    [
        "",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        "::ffff:127.0.0.1",
        "224.0.0.1",
        "fe80::1",
        "fd00::1%eth0",
        "user@192.168.0.1",
        "192.168.0.1/?token=test",
    ],
)
def test_unusable_address_omits_code(monkeypatch, host):
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(device_identity, "local_ipv4", lambda **kwargs: host)
    assert drm_idle_qr.payload() == {}


def test_qr_settings_refresh_the_splash_after_save(monkeypatch):
    current = {"idle_qr_enabled": True}
    updates = []
    monkeypatch.setattr(state, "get_settings", lambda: current.copy())
    monkeypatch.setattr(
        state, "update_settings", lambda patch: current.update(patch) or current.copy()
    )
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(device_identity, "local_ipv4", lambda **kwargs: "192.168.1.23")
    monkeypatch.setattr(
        player, "refresh_drm_idle_qr", lambda: updates.append(drm_idle_qr.payload())
    )
    client = TestClient(create_app(testing=True))
    for key, value in [("idle_qr_size", 222), ("idle_qr_enabled", False)]:
        response = client.post("/settings", json={key: value})
        assert response.status_code == 200
        assert key in response.json()["live_applied"]
    assert len(updates) == 2
    assert updates[0]["size"] == 222
    assert updates[1] == {}

    def failed_refresh():
        raise OSError("splash socket is unavailable")

    monkeypatch.setattr(player, "refresh_drm_idle_qr", failed_refresh)
    result = client.post("/settings", json={"idle_qr_enabled": True}).json()
    assert "idle_qr_enabled" in result["live_apply_failed"]
    assert "idle_qr_enabled" not in result["live_applied"]
