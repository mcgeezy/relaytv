# SPDX-License-Identifier: GPL-3.0-only
"""Read-path work and ownership at status and public media boundaries."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
from unittest.mock import Mock

from fastapi.responses import StreamingResponse
import httpx
import pytest

from relaytv_app import api_auth, i18n, main, player, public_media, routes, state
from relaytv_app import thumb_cache, video_profile
from relaytv_app.routes import _shared


def test_streaming_reads_bypass_auth_and_middleware_tasks(monkeypatch):
    app = main.create_app(testing=True)
    configured = Mock(return_value="secret")
    bearer = Mock(wraps=api_auth.bearer_token_from_header)
    threshold = Mock(return_value=1000)
    monkeypatch.setattr(api_auth, "configured_api_token", configured)
    monkeypatch.setattr(api_auth, "bearer_token_from_header", bearer)
    monkeypatch.setattr(main, "slow_request_threshold_ms", threshold)
    calls = []

    @app.get("/assets/test-stream")
    async def stream():
        calls.append(asyncio.current_task())
        return StreamingResponse(iter([b"a", b"b"]))

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/assets/test-stream")).content == b"ab"
            assert calls == [asyncio.current_task()]
            configured.assert_not_called()
            threshold.assert_not_called()
            response = await client.post("/missing", headers={"Authorization": "Bearer secret"})
            assert response.status_code == 404
            configured.assert_called_once()
            bearer.assert_called_once()
            assert (await client.get("/snapshot/")).status_code == 401

    asyncio.run(scenario())


def test_status_shares_probes_and_respects_route_hooks(monkeypatch):
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "drm_notification_mode", lambda: False)
    monkeypatch.setenv("RELAYTV_QT_OVERLAY_ENABLED", "0")
    monkeypatch.delenv("RELAYTV_QT_NATIVE_TOASTS", raising=False)
    probes = []
    for owner, name, value in (
        (routes, "_qt_shell_runtime_running", True),
        (routes, "_display_session_available", True),
        (routes, "_x11_mode_notifications", True),
        (video_profile, "get_profile", {"decode_profile": "arm_safe"}),
    ):
        probe = Mock(return_value=value, name=name)
        monkeypatch.setattr(owner, name, probe)
        probes.append(probe)
    status = routes._status_payload()
    assert status["qt_shell_running"] and status["x11_overlay_mode"]
    for probe in probes:
        probe.assert_called_once()
    read = Mock(wraps=state.get_settings)
    monkeypatch.setattr(state, "get_settings", read)
    routes._playback_state_fast_snapshot()
    read.assert_called_once()


@pytest.mark.parametrize("hit", [False, True])
def test_profile_copy_never_holds_refresh_lock(monkeypatch, hit):
    entered, release = threading.Event(), threading.Event()

    class SlowCopy:
        def __deepcopy__(self, memo):
            entered.set()
            assert release.wait(5)
            return self

    monkeypatch.setattr(video_profile, "_build_profile", lambda: {"value": SlowCopy()})
    video_profile.reset_cache_for_tests()
    if hit:
        release.set()
        video_profile.get_profile()
        entered.clear()
        release.clear()
    with ThreadPoolExecutor(2) as pool:
        read = pool.submit(video_profile.get_profile)
        try:
            assert entered.wait(2)
            pool.submit(video_profile.invalidate_cache).result(timeout=1)
        finally:
            release.set()
            read.result(timeout=3)
            video_profile.reset_cache_for_tests()


def test_thumbnail_annotation_is_private_and_prune_invalidates_presence(monkeypatch, tmp_path):
    monkeypatch.setattr(thumb_cache, "THUMB_DIR", str(tmp_path))
    monkeypatch.setattr(thumb_cache, "THUMB_RETENTION_SEC", 1)
    item = {"thumbnail": "https://example.org/image.jpg"}
    tid = thumb_cache.thumb_id(item["thumbnail"])
    path = tmp_path / f"{tid}.jpg"
    path.write_bytes(b"image")
    os.utime(path, (1, 1))
    count = 0
    stat = os.stat

    def observe(filename, *args, **kw):
        nonlocal count
        if filename == str(path):
            count += 1
        return stat(filename, *args, **kw)

    monkeypatch.setattr(os, "stat", observe)
    for _ in range(2):
        result = _shared._annotate_upload_item(item)
        assert result["thumbnail_local"] == thumb_cache.local_rel_path(tid)
        assert "thumbnail_local" not in item
    assert count == 1
    thumb_cache._prune_thumb_dir(force=True)
    assert not path.exists()
    assert "thumbnail_local" not in _shared._annotate_upload_item(item)


def test_thumbnail_prune_fences_inflight_stat(monkeypatch, tmp_path):
    path = str(tmp_path / "thumbnail.jpg")
    with open(path, "wb") as f:
        f.write(b"image")
    entered, release = threading.Event(), threading.Event()
    check = thumb_cache._nonempty_file

    def blocked(filename):
        present = check(filename)
        entered.set()
        assert release.wait(5)
        return present

    monkeypatch.setattr(thumb_cache, "_nonempty_file", blocked)
    with ThreadPoolExecutor(1) as pool:
        read = pool.submit(thumb_cache._thumbnail_present, path)
        try:
            assert entered.wait(2)
            thumb_cache._safe_rm(path)
        finally:
            release.set()
        assert not read.result()
    assert not thumb_cache._thumbnail_present(path)


def test_cached_translation_keeps_public_catalog_isolated(tmp_path, monkeypatch):
    (tmp_path / "en.json").write_text(json.dumps({"test": "Hello", "empty": "", "bad": 123}))
    catalog = i18n.load_catalog("en", locales_dir=tmp_path)
    assert catalog == {"test": "Hello"}
    catalog["test"] = "changed"
    original = i18n._load_raw_locale_file("en", locales_dir=tmp_path)[1]
    assert original is i18n._load_raw_locale_file("en", locales_dir=tmp_path)[1]
    monkeypatch.setattr(i18n, "load_catalog", lambda *a, **kw: pytest.fail("catalog copied"))
    assert i18n.t("test", locales_dir=tmp_path) == "Hello"


def test_queryless_redaction_and_nested_credentials(monkeypatch):
    monkeypatch.setattr(public_media, "parse_qsl", lambda *a, **kw: pytest.fail("empty query"))
    item = {
        "url": "rtsp://user:pw@example.org/live#token",
        "_stream": "private",
        "tags": [{"_secret": 1, "text": "See HTTPS://user:pw@example.org/movie"}],
    }
    assert public_media.public_media_item(item) == {
        "url": "rtsp://example.org/live",
        "tags": [{"text": "See https://example.org/movie"}],
    }
