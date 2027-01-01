# SPDX-License-Identifier: GPL-3.0-only
"""Qt shell route/ops hardening: telemetry provenance, toast SSRF, idle handoff, scripts."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from relaytv_app import routes
import importlib

from relaytv_app.realtime import realtime_hub

overlay_mod = importlib.import_module("relaytv_app.routes.overlay")

ROOT = Path(__file__).resolve().parents[1]
VALIDATE = ROOT / "scripts" / "validate-native-qt-telemetry.sh"


def _fast_snapshot(monkeypatch, runtime: dict, ipc: dict) -> dict:
    monkeypatch.setattr(routes.player, "qt_shell_runtime_telemetry", lambda **kw: dict(runtime))
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: dict(ipc))
    monkeypatch.setattr(routes, "_session_playing_fast", lambda: ("playing", True, False))
    return routes._playback_state_fast_snapshot()


_RUNTIME = {
    "selected": True,
    "available": True,
    "freshness": "fresh",
    "mpv_runtime_playback_active": True,
    "mpv_runtime_time_pos": 5.0,
    "mpv_runtime_duration": 100.0,
    "mpv_runtime_sample_detail": "subprocess_runtime_ipc",
}


def test_fast_snapshot_keeps_qt_source_when_runtime_has_all_fields(monkeypatch):
    runtime = {**_RUNTIME, "mpv_runtime_volume": 50, "mpv_runtime_mute": False}
    calls = []
    monkeypatch.setattr(
        routes.player, "mpv_get_many", lambda props: calls.append(props) or {"volume": 1}
    )
    snap = _fast_snapshot(monkeypatch, runtime, {"volume": 1})
    assert snap["playback_telemetry_source"] == "qt_runtime"
    assert snap["playback_telemetry_freshness"] == "fresh"
    assert snap["volume"] == 50


def test_fast_snapshot_backfill_preserves_qt_provenance(monkeypatch):
    snap = _fast_snapshot(monkeypatch, dict(_RUNTIME), {"volume": 77, "mute": False})
    assert snap["volume"] == 77
    assert snap["mute"] is False
    assert snap["playback_telemetry_source"] == "qt_runtime"
    assert snap["playback_telemetry_freshness"] == "fresh"


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1:9999/x.png",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "ftp://example.com/a.png",
        "//evil.example/a.png",
        "http://user:pw@example.com/a.png",
        "http://[::1]:9999/a.png",
        "http://localhost:9999/a.png",
        "http://metadata.google.internal/a",
        "http://0.0.0.0/a.png",
        "http://example.com/a.png\r\nX: y",
    ],
)
@pytest.mark.parametrize("native", [False, True])
def test_toast_image_url_rejects_unsafe_urls(monkeypatch, url, native):
    monkeypatch.setattr(routes, "_overlay_prefers_native_qt_toast", lambda image_url=None: native)
    assert routes._native_qt_toast_image_url(url) is None


def test_toast_image_url_web_allows_lan_and_public_urls(monkeypatch):
    monkeypatch.setattr(routes, "_overlay_prefers_native_qt_toast", lambda image_url=None: False)
    for url in ("http://10.0.0.5:8123/api/camera_proxy/x", "https://example.com/cam.jpg"):
        assert routes._native_qt_toast_image_url(url) == url


def test_toast_image_url_native_requires_cache(monkeypatch):
    monkeypatch.setattr(routes, "_overlay_prefers_native_qt_toast", lambda image_url=None: True)
    url = "https://example.com/cam.jpg"

    def fail(item):
        return None

    monkeypatch.setattr(overlay_mod, "attach_local_thumbnail", fail)
    monkeypatch.setattr(overlay_mod, "ensure_cached_sync", lambda tid: False)
    assert routes._native_qt_toast_image_url(url) is None

    def ok(item):
        item["thumbnail_local"] = "/thumbs/abc.jpg"

    monkeypatch.setattr(overlay_mod, "attach_local_thumbnail", ok)
    assert routes._native_qt_toast_image_url(url) == "/thumbs/abc.jpg"


def test_toast_image_url_passes_local_and_data_and_blank():
    assert routes._native_qt_toast_image_url("/thumbs/a.jpg") == "/thumbs/a.jpg"
    data = "data:image/png;base64,AAAA"
    assert routes._native_qt_toast_image_url(data) == data
    assert routes._native_qt_toast_image_url("  ") is None
    assert routes._native_qt_toast_image_url(None) is None


@pytest.mark.parametrize("native", [False, True])
def test_push_toast_never_forwards_ssrf_url(monkeypatch, native):
    # Both sinks below are desktop sinks. An inherited DRM backend bypasses both.
    monkeypatch.setenv("RELAYTV_MODE", "x11")
    monkeypatch.setattr(routes.player, "drm_notification_mode", lambda: False)
    pushed: list[dict] = []
    native_calls: list[dict] = []
    monkeypatch.setattr(routes, "_x11_overlay_push", lambda payload: pushed.append(payload))
    monkeypatch.setattr(routes, "_overlay_prefers_native_qt_toast", lambda image_url=None: native)
    monkeypatch.setattr(
        routes.player,
        "qt_shell_runtime_overlay_toast",
        lambda **kw: native_calls.append(kw) or {"error": "success"},
    )
    monkeypatch.setattr(realtime_hub, "subscriber_count", lambda ch: 1)
    routes._push_overlay_toast(text="hi", image_url="http://169.254.169.254/x.png")
    sent = native_calls if native else pushed
    assert sent, "toast was not delivered"
    assert sent[0]["image_url"] is None


@pytest.mark.parametrize("x11_available", [True, False])
def test_idle_settings_sync_releases_desktop_even_if_overlay_unavailable(
    monkeypatch, tmp_path, x11_available
):
    stops: list[dict] = []
    starts: list[bool] = []

    def failed_launch(*args, **kwargs):
        starts.append(True)
        raise OSError("overlay unavailable")

    monkeypatch.setenv("RELAYTV_OVERLAY_LOG", str(tmp_path / "overlay.log"))
    monkeypatch.setattr(routes.x11_overlay, "_OVERLAY_PROC", None)
    monkeypatch.setattr(subprocess, "Popen", failed_launch)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes, "_idle_dashboard_enabled_for_player", lambda: False)
    monkeypatch.setattr(routes, "_idle_notifications_enabled_for_player", lambda: True)
    monkeypatch.setattr(routes, "_idle_visual_surface_enabled_for_player", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_running", lambda: bool(not stops), raising=False)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True, raising=False)
    monkeypatch.setattr(routes.x11_overlay, "overlay_enabled", lambda: True)
    monkeypatch.setattr(routes.x11_overlay, "x11_session", lambda: x11_available)
    monkeypatch.setattr(
        routes.player, "ensure_qt_shell_idle", lambda **kw: pytest.fail("fullscreen fallback")
    )
    monkeypatch.setattr(routes.x11_overlay, "stop_overlay", lambda: None)
    monkeypatch.setattr(
        routes.playback_service, "stop_all", lambda **kw: stops.append(dict(kw))
    )
    routes._sync_idle_visual_surfaces_after_settings()
    assert stops == [{"restart_splash": False, "retire_intents": False}]
    assert starts == ([True] if x11_available else [])


def test_scripts_pass_bash_syntax_check():
    subprocess.run(
        ["bash", "-n", str(VALIDATE), str(ROOT / "scripts" / "host-ops.sh")], check=True
    )


def test_host_ops_soak_no_longer_wipes_explicit_flags():
    text = (ROOT / "scripts" / "host-ops.sh").read_text()
    assert 'if [[ "$soak_profile" == "native_qt" ]]; then\n    mode=""' not in text


def test_validate_script_adds_bearer_on_post(tmp_path):
    text = VALIDATE.read_text()
    assert 'headers["Authorization"] = f"Bearer {token}"' in text
    assert "tests/test_qt_shell_backend.py" not in text
    assert "app/relaytv_app/routes.py" not in text
    assert 'method != "GET"' in text


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
def test_validate_script_dry_run_succeeds_and_hides_token():
    env = dict(os.environ)
    env.update(
        {
            "RUN_LIVE_CHECKS": "0",
            "RELAYTV_API_TOKEN": "s3cr3t-token-value",
            # avoid recursive full pytest run inside the script
            "PYTEST_BIN": "true",
        }
    )
    res = subprocess.run(
        [str(VALIDATE)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "s3cr3t-token-value" not in res.stdout + res.stderr
    assert VALIDATE.stat().st_mode & stat.S_IXUSR


def test_fast_snapshot_without_qt_values_reports_mpv_ipc(monkeypatch):
    runtime = {
        "selected": True,
        "available": True,
        "freshness": "fresh",
        "mpv_runtime_playback_active": True,
    }
    snap = _fast_snapshot(monkeypatch, runtime, {"volume": 7, "mute": False, "time-pos": 1.0})
    assert snap["playback_telemetry_source"] == "mpv_ipc"


def test_toast_image_blocks_dns_resolved_loopback_on_foreign_port(monkeypatch):
    monkeypatch.setattr(routes, "_overlay_prefers_native_qt_toast", lambda _u=None: False)
    monkeypatch.setattr(routes.config, "server_port", lambda: 8787)
    monkeypatch.setattr(
        overlay_mod.socket,
        "getaddrinfo",
        lambda host, port, type=0: (
            [(overlay_mod.socket.AF_INET, overlay_mod.socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
            if host == "loopback-alias.lan"
            else []
        ),
    )
    assert overlay_mod._native_qt_toast_image_url("http://loopback-alias.lan:631/admin.png") is None
    assert (
        overlay_mod._native_qt_toast_image_url("http://loopback-alias.lan:8787/thumbs/ok.png")
        == "http://loopback-alias.lan:8787/thumbs/ok.png"
    )


def test_idle_settings_sync_skips_stop_all_when_playback_intent_resolving(monkeypatch):
    stops: list[dict] = []
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "playback_any_intent_loading", lambda: False, raising=False)
    monkeypatch.setattr(routes.player, "playback_any_intent_active", lambda: True, raising=False)
    monkeypatch.setattr(routes, "_idle_visual_surface_enabled_for_player", lambda: False)
    monkeypatch.setattr(
        routes.playback_service, "stop_all", lambda **kw: stops.append(dict(kw))
    )
    routes._sync_idle_visual_surfaces_after_settings()
    assert stops == []


def test_native_queue_toast_registers_lan_artwork_with_provider(monkeypatch):
    from relaytv_app import thumb_cache

    url = "http://192.168.1.50:8096/Items/42/Images/Primary"
    tid = thumb_cache.thumb_id(url)
    monkeypatch.setattr(thumb_cache, "_SRC_BY_ID", {})
    monkeypatch.setattr(thumb_cache, "_ALLOW_PRIVATE_BY_ID", {})
    failed = {tid: 1.0}
    monkeypatch.setattr(thumb_cache, "_FAILED_AT", failed)
    monkeypatch.setattr(thumb_cache, "start_worker", lambda: None)
    monkeypatch.setattr(thumb_cache, "_claim_thumb", lambda key: False)
    monkeypatch.setattr(routes, "_overlay_prefers_native_qt_toast", lambda *_: True)
    monkeypatch.setattr(overlay_mod, "ensure_cached_sync", thumb_cache._thumb_allows_private)
    assert routes._native_qt_toast_image_url(url) is None
    images = []

    def capture(**kwargs):
        images.append(overlay_mod._native_qt_toast_image_url(
            kwargs["image_url"], media_item=kwargs["media_item"]
        ))

    monkeypatch.setattr(routes, "_push_overlay_toast", capture)
    item = {"provider": "jellyfin", "thumbnail": url, "title": "Film"}
    overlay_mod._push_queue_added_toast(item, "Film")
    assert images == [f"/thumbs/{tid}.jpg"]
    assert tid not in failed
    assert "thumbnail_local" not in item
