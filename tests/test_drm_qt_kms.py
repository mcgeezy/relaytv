# SPDX-License-Identifier: GPL-3.0-only
"""Direct Qt display selection and web overlay behaviour without a desktop."""

from importlib import import_module
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from relaytv_app import devices, drm_qt, host_topology, player, routes, state
from relaytv_app.config import runtime_config
from relaytv_app.main import create_app
from relaytv_app.realtime import realtime_hub
from relaytv_app.settings_registry import sync_runtime_config_from_settings

overlay = import_module("relaytv_app.routes.overlay")


@pytest.fixture(autouse=True)
def kms(monkeypatch):
    for name in (
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "QT_QPA_EGLFS_KMS_CONFIG",
        "RELAYTV_DRM_CONNECTOR",
        "RELAYTV_DRM_MODE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RELAYTV_MODE", "drm-qt")
    monkeypatch.setenv("RELAYTV_QT_NATIVE_TOASTS", "0")
    monkeypatch.setenv("RELAYTV_IDLE_NOTIFICATIONS_ENABLED", "1")
    runtime_config.refresh_from_env()
    monkeypatch.delenv("RELAYTV_PI_GENERATION", raising=False)
    monkeypatch.setattr(host_topology, "host_model", lambda: "")


@pytest.fixture
def connectors(tmp_path, monkeypatch):
    for name in ("card0-VGA-1", "card1-DP-2", "card1-HDMI-A-1", "card1-HDMI-A-2"):
        entry = tmp_path / name
        entry.mkdir()
        (entry / "status").write_text("disconnected" if name.endswith("A-2") else "connected")
        (entry / "modes").write_text("3840x2160\n1920x1080\n1280x720\n")
    scan = devices.list_drm_connectors
    monkeypatch.setattr(
        devices, "list_drm_connectors", lambda **opts: scan(base=str(tmp_path), **opts)
    )
    exists = os.path.exists
    mapped = {"/dev/dri/card1"}
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: str(p) in mapped if str(p).startswith("/dev/dri/") else exists(p),
    )
    return mapped


def config_for(**settings):
    child = {}
    drm_qt.configure_kms(child, settings)
    assert child["QT_QPA_EGLFS_HIDECURSOR"] == "1"
    assert "QT_QPA_EGLFS_KMS_CONFIG" not in os.environ
    path = Path(child["QT_QPA_EGLFS_KMS_CONFIG"])
    assert path.parent.stat().st_mode & 0o077 == 0
    return json.loads(path.read_text())


@pytest.mark.parametrize(
    "connector,expected", [("DVI-D-1", "DVI1"), ("DisplayPort-2", "DP2"), ("eDP-1", "eDP1")]
)
def test_qt_connector_names(connector, expected):
    assert drm_qt._qt_name(connector) == expected


def test_mapped_card_single_output(connectors):
    data = config_for()
    assert data["device"] == "/dev/dri/card1"
    assert data["outputs"] == [
        {"name": "DP2", "primary": True, "mode": "preferred"},
        {"name": "HDMI1", "mode": "skip"},
        {"name": "HDMI2", "mode": "skip"},
    ]
    connectors.add("/dev/dri/card0")
    assert config_for(drm_connector="VGA-1")["outputs"] == [
        {"name": "VGA1", "primary": True, "mode": "preferred"}
    ]


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("", "1920x1080"),
        ("highest", "3840x2160"),
        ("preferred", "preferred"),
        ("1280x720@60", "1280x720@60"),
    ],
)
def test_pi_uhd(monkeypatch, connectors, mode, expected):
    monkeypatch.setattr(host_topology, "host_model", lambda: "Raspberry Pi 4 Model B")
    data = config_for(drm_connector="card1-HDMI-A-1", drm_mode=mode)
    assert data["outputs"][0] == {"name": "HDMI1", "primary": True, "mode": expected}
    assert drm_qt._mode({}, {"modes": ["1280x720"]}) == "preferred"


@pytest.mark.parametrize("connector", ["HDMI-A-2", "card0-VGA-1", "DP-3"])
def test_unavailable_output_does_not_take_another_display(connectors, connector):
    assert not drm_qt.connected({"drm_connector": connector})
    with pytest.raises(RuntimeError, match="connected KMS"):
        config_for(drm_connector=connector)


def test_pi_generation_override_without_device_tree(monkeypatch, connectors):
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    assert config_for()["outputs"][0]["mode"] == "1920x1080"


def test_config_override(monkeypatch, tmp_path):
    path = tmp_path / "operator.json"
    path.write_text("{}")
    key = "QT_QPA_EGLFS_KMS_CONFIG"
    monkeypatch.setenv(key, str(path))
    env = dict(os.environ)
    assert drm_qt.connected({})
    drm_qt.configure_kms(env, {})
    assert env[key] == str(path)
    assert path.read_text() == "{}"


@pytest.fixture
def shell(monkeypatch):
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(
        state,
        "SETTINGS",
        {"video_mode": "x11", "idle_dashboard_enabled": False, "idle_notifications_enabled": True},
    )
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "ensure_qt_shell_idle", Mock())
    monkeypatch.setattr(overlay, "_playback_busy_for_idle_sync", lambda: False)
    monkeypatch.setattr(overlay.playback_service, "stop_all", Mock(side_effect=pytest.fail))
    monkeypatch.setattr(overlay.x11_overlay, "start_overlay", Mock(side_effect=pytest.fail))
    monkeypatch.setattr(overlay.x11_overlay, "stop_overlay", Mock())
    monkeypatch.setattr(realtime_hub, "subscriber_count", lambda channel: 1)
    monkeypatch.setattr(routes, "_x11_overlay_push", Mock(return_value="delivered"))
    return TestClient(create_app())


def test_rollback_preserves_saved_mode(shell, monkeypatch):
    sync_runtime_config_from_settings(state.SETTINGS)
    assert runtime_config.snapshot().raw("RELAYTV_VIDEO_MODE") == "drm"
    assert state.get_settings()["video_mode"] == "drm"
    assert shell.get("/settings").json()["video_mode"] == "drm"
    assert shell.post("/settings", json={"video_mode": "x11"}).status_code == 400
    monkeypatch.setenv("RELAYTV_MODE", "x11")
    assert state.get_settings()["video_mode"] == "x11"


@pytest.mark.parametrize("enabled", [True, False])
def test_dashboard_off_keeps_shell(shell, enabled):
    state.SETTINGS["idle_notifications_enabled"] = enabled
    overlay._sync_idle_visual_surfaces_after_settings()
    player.ensure_qt_shell_idle.assert_called_once()
    overlay.playback_service.stop_all.assert_not_called()


def test_no_shell_never_launches_x11(shell, monkeypatch):
    monkeypatch.setattr(player, "_qt_shell_running", lambda: False)
    cap = shell.get("/notifications/capabilities").json()
    assert cap["visual_runtime_mode"] == "qt_shell"
    assert cap["notifications_reason"] == "qt_shell_unavailable"
    assert not cap["notifications_deliverable"]
    overlay._ensure_notification_surface()
    player.ensure_qt_shell_idle.assert_called_once()
    assert overlay._push_overlay_toast(text="missing") == "unavailable"
    overlay.x11_overlay.start_overlay.assert_not_called()


@pytest.mark.parametrize("session", ["closed", "idle", "playing", "paused"])
def test_idle_notifications_respect_preference(shell, session):
    state.SETTINGS["idle_notifications_enabled"] = False
    state.SESSION_STATE = session
    allowed = session in ("playing", "paused")
    cap = shell.get("/notifications/capabilities").json()
    assert cap["notification_strategy"] == "overlay"
    assert cap["notifications_deliverable"] is allowed
    result = shell.post("/notify", json={"text": "Hello"})
    assert result.status_code == 200
    assert routes._x11_overlay_push.called is allowed


def test_dashboard_off_keeps_overlay_transparent_and_reenable_reserves_qr(tmp_path):
    """Run the real overlay in Chromium with only loopback requests stubbed."""
    import shutil
    import subprocess

    if (
        not shutil.which("node")
        or subprocess.run(
            ["node", "-e", "require.resolve('playwright')"], capture_output=True
        ).returncode
    ):
        pytest.skip("requires Playwright")
    page = tmp_path / "overlay.html"
    page.write_bytes(routes.x11_overlay_page().body)
    script = """
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
(async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({viewport: {width: 1920, height: 1080}});
    page.setDefaultTimeout(3000);
    await page.route('**/*', route => {
      const path = new URL(route.request().url()).pathname;
      if (path === '/x11/overlay') return route.fulfill({path: process.argv[1]});
      if (path === '/static/ui/realtime_transport.js')
        return route.fulfill({path: process.argv[2]});
      if (path === '/idle') return route.fulfill({contentType: 'text/html',
        body: '<div id="idleQrWrap" style="position:fixed;right:18px;bottom:18px;width:280px;height:320px"></div>'});
      return route.fulfill({json: {state: 'closed', playing: false, idle_dashboard_enabled: false}});
    });
    await page.goto('http://127.0.0.1/x11/overlay');
    await page.waitForFunction(() => !document.body.classList.contains('playing'));
    const background = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    assert.equal(await background(), 'rgba(0, 0, 0, 0)');
    await page.evaluate(() => {
      stopNowPlayingPoll();
      applyOverlayPlaybackState({state:'idle', idle_dashboard_enabled:true});
      addToast({position:'bottom-right', text:'Hello', duration:10});
    });
    await page.waitForFunction(() => document.querySelector('.idleFrame').contentDocument?.getElementById('idleQrWrap'));
    await page.waitForFunction(() => document.getElementById('toasts').getBoundingClientRect().bottom < 742);
    assert.equal(await page.locator('.toast').count(), 1);
    assert.equal(await background(), 'rgba(0, 0, 0, 0)');
    await page.evaluate(() => applyOverlayPlaybackState({state:'playing', playing:true}));
    assert.equal(await background(), 'rgba(0, 0, 0, 0)');
    assert.ok(await page.evaluate(() => document.getElementById('toasts').getBoundingClientRect().bottom > 1000));
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode=1; });
"""
    transport = Path(overlay.__file__).parents[1] / "static/ui/realtime_transport.js"
    subprocess.run(["node", "-e", script, str(page), str(transport)], check=True, timeout=20)


@pytest.mark.parametrize(
    "age,alive,expected", [(0.1, True, "1920x1080"), (5, True, ""), (0.1, False, "")]
)
def test_active_mode_uses_live_qt_screen_not_console(shell, monkeypatch, age, alive, expected):
    profile = {"display_active_mode": "3840x2160", "display_preferred_mode": "3840x2160"}
    monkeypatch.setattr(player.video_profile, "get_profile", lambda: profile)
    heartbeat = {"alive": alive, "qt_screen_mode": "1920x1080"}
    monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: (heartbeat, age, "ok"))
    actual = shell.get("/runtime/capabilities").json()["video_profile"]
    assert actual["display_active_mode"] == expected
    assert actual["display_preferred_mode"] == "3840x2160"
    assert profile["display_active_mode"] == "3840x2160"
