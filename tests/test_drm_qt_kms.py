# SPDX-License-Identifier: GPL-3.0-only
"""Direct Qt display selection and web overlay behaviour without a desktop."""

from importlib import import_module
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from relaytv_app import config, devices, drm_qt, host_topology, player, routes, state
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
    assert child["QT_QPA_EGLFS_HIDECURSOR"] == "0"
    assert "QT_QPA_EGLFS_KMS_CONFIG" not in os.environ
    path = Path(child["QT_QPA_EGLFS_KMS_CONFIG"])
    assert path.parent.stat().st_mode & 0o077 == 0
    return json.loads(path.read_text())


@pytest.mark.parametrize("mode,override,expected", [
    ("hidden", None, "1"), ("visible", None, "0"), ("hidden", "0", "0"), ("autohide", "1", "1"),
])
def test_cursor_mode_honors_child_environment(mode, override, expected):
    env = {"RELAYTV_QT_CURSOR_MODE": mode, "QT_QPA_EGLFS_KMS_CONFIG": "/custom/kms.json"}
    if override is not None:
        env["QT_QPA_EGLFS_HIDECURSOR"] = override
    drm_qt.configure_kms(env, {})
    assert env["QT_QPA_EGLFS_HIDECURSOR"] == expected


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


def _add_connector(base: Path, name: str, status: str, modes: str = "1920x1080\n") -> None:
    entry = base / name
    entry.mkdir(exist_ok=True)
    (entry / "status").write_text(status + "\n")
    (entry / "modes").write_text(modes)


@pytest.mark.parametrize(
    "selected_connector,dvi_statuses",
    [
        ("DVI-D-1", (("D", "connected"), ("I", "disconnected"), ("A", "disconnected"))),
        ("DVI-I-1", (("D", "disconnected"), ("I", "connected"))),
    ],
)
def test_dvi_alias_selected_output_wins_with_unique_names(
    connectors, tmp_path, selected_connector, dvi_statuses
):
    for kind, status in dvi_statuses:
        _add_connector(tmp_path, f"card1-DVI-{kind}-1", status)
    assert drm_qt.connected({"drm_connector": selected_connector})
    data = config_for(drm_connector=selected_connector)
    names = [entry["name"] for entry in data["outputs"]]
    assert len(names) == len(set(names))
    assert data["outputs"] == [
        {"name": "DVI1", "primary": True, "mode": "preferred"},
        {"name": "DP2", "mode": "skip"},
        {"name": "HDMI1", "mode": "skip"},
        {"name": "HDMI2", "mode": "skip"},
    ]


def test_non_selected_dvi_aliases_deduplicate_skip_and_preserve_hdmi_dp(connectors, tmp_path):
    _add_connector(tmp_path, "card1-DVI-D-1", "connected")
    _add_connector(tmp_path, "card1-DVI-I-1", "connected")
    hdmi = config_for(drm_connector="HDMI-A-1")
    assert hdmi["outputs"] == [
        {"name": "HDMI1", "primary": True, "mode": "preferred"},
        {"name": "DP2", "mode": "skip"},
        {"name": "DVI1", "mode": "skip"},
        {"name": "HDMI2", "mode": "skip"},
    ]
    dp = config_for(drm_connector="DP-2")
    assert dp["outputs"] == [
        {"name": "DP2", "primary": True, "mode": "preferred"},
        {"name": "DVI1", "mode": "skip"},
        {"name": "HDMI1", "mode": "skip"},
        {"name": "HDMI2", "mode": "skip"},
    ]


def test_distinct_dvi_numbers_and_cards_do_not_collide(connectors, tmp_path):
    connectors.add("/dev/dri/card0")
    _add_connector(tmp_path, "card0-DVI-I-1", "connected")
    _add_connector(tmp_path, "card1-DVI-D-1", "connected")
    _add_connector(tmp_path, "card1-DVI-I-2", "connected")
    data = config_for(drm_connector="card1-DVI-D-1")
    assert data["device"] == "/dev/dri/card1"
    assert data["outputs"] == [
        {"name": "DVI1", "primary": True, "mode": "preferred"},
        {"name": "DP2", "mode": "skip"},
        {"name": "DVI2", "mode": "skip"},
        {"name": "HDMI1", "mode": "skip"},
        {"name": "HDMI2", "mode": "skip"},
    ]


@pytest.mark.parametrize("requested", ["DVI-D-1", "card1-DVI-D-1", "DVI-I-1"])
def test_ambiguous_connected_dvi_aliases_fail_explicitly_when_requested(
    connectors, tmp_path, requested
):
    _add_connector(tmp_path, "card1-DVI-D-1", "connected")
    _add_connector(tmp_path, "card1-DVI-I-1", "connected")
    assert not drm_qt.connected({"drm_connector": requested})
    env: dict[str, str] = {}
    with pytest.raises(RuntimeError, match=r"Ambiguous connected KMS outputs.*DVI1"):
        drm_qt.configure_kms(env, {"drm_connector": requested})
    assert "QT_QPA_EGLFS_KMS_CONFIG" not in env


def test_ambiguous_connected_dvi_aliases_auto_select_behavior(tmp_path, monkeypatch):
    _add_connector(tmp_path, "card1-DVI-D-1", "connected")
    _add_connector(tmp_path, "card1-DVI-I-1", "connected")
    scan = devices.list_drm_connectors
    monkeypatch.setattr(
        devices, "list_drm_connectors", lambda **opts: scan(base=str(tmp_path), **opts)
    )
    exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: str(p) == "/dev/dri/card1" if str(p).startswith("/dev/dri/") else exists(p),
    )
    assert not drm_qt.connected({})
    env: dict[str, str] = {}
    with pytest.raises(RuntimeError, match=r"Ambiguous connected KMS outputs.*DVI1"):
        drm_qt.configure_kms(env, {})
    assert "QT_QPA_EGLFS_KMS_CONFIG" not in env

    # With an unambiguous connected output also present, auto-select chooses it safely.
    _add_connector(tmp_path, "card1-HDMI-A-1", "connected")
    assert drm_qt.connected({})
    data = config_for()
    assert data["outputs"] == [
        {"name": "HDMI1", "primary": True, "mode": "preferred"},
        {"name": "DVI1", "mode": "skip"},
    ]


@pytest.mark.parametrize(
    "raw_mode,expected_qt",
    [
        ("1920x1080@59.94", "1920x1080@60"),
        ("1920x1080@23.976", "1920x1080@24"),
        ("1920x1080@29.97", "1920x1080@30"),
        ("1920x1080@59.94i", "1920x1080@60"),
        ("1920x1080@23.976p", "1920x1080@24"),
        ("1920x1080@50.0", "1920x1080@50"),
        ("1920x1080@59.4", "1920x1080@59"),
        ("1920x1080@59.5", "1920x1080@60"),
        ("1920x1080@60", "1920x1080@60"),
        ("1920x1080@0.4", "1920x1080"),
        ("1920x1080i", "1920x1080"),
    ],
)
def test_fractional_refresh_normalized_for_qt_without_changing_classic_mpv(
    connectors, monkeypatch, raw_mode, expected_qt
):
    # Classic mpv consumes normalize_drm_mode directly and keeps fractional rates intact.
    assert config.normalize_drm_mode(raw_mode, strict=True) == raw_mode
    assert drm_qt._mode({"drm_mode": raw_mode}, {"modes": ["1920x1080"]}) == expected_qt
    data = config_for(drm_connector="HDMI-A-1", drm_mode=raw_mode)
    assert data["outputs"][0] == {"name": "HDMI1", "primary": True, "mode": expected_qt}
    monkeypatch.setenv("RELAYTV_DRM_MODE", raw_mode)
    runtime_config.refresh_from_env()
    assert config_for(drm_connector="DP-2")["outputs"][0] == {
        "name": "DP2",
        "primary": True,
        "mode": expected_qt,
    }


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
