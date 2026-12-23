# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the notification routes with a DRM process and a private test socket."""

import json
import os
import shutil
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from relaytv_app import drm_thumbnail, player, resolver, routes, state, thumb_cache, video_profile
from relaytv_app.config import runtime_config
from relaytv_app.drm_thumbnail import prepare_bitmap
from relaytv_app.main import create_app
from relaytv_app.realtime import realtime_hub


def _unexpected(*args, **kwargs):
    pytest.fail("unexpected desktop, image, or IPC operation")


@pytest.fixture
def drm(monkeypatch, tmp_path):
    settings = {"video_mode": "drm", "locale": "en"}
    monkeypatch.setenv("RELAYTV_MODE", "drm")
    monkeypatch.setenv("RELAYTV_PLAYER_BACKEND", "mpv")
    monkeypatch.setenv("RELAYTV_OVERLAY_TOAST_IMAGES", "1")
    monkeypatch.setenv("RELAYTV_SPLASH", "1")
    monkeypatch.setenv("RELAYTV_IDLE_DASHBOARD_ENABLED", "1")
    monkeypatch.setenv("RELAYTV_IDLE_NOTIFICATIONS_ENABLED", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setattr(state, "get_settings", lambda: settings)
    monkeypatch.setattr(state, "SESSION_STATE", "paused")
    monkeypatch.setattr(player, "SPLASH_PROC", None)
    path = str(tmp_path / "mpv.sock")
    proc = SimpleNamespace(
        pid=os.getpid(),
        poll=lambda: None,
        args=[
            "mpv",
            "--gpu-context=drm",
            f"--input-ipc-server={path}",
            f"--script={player._DRM_NOTIFY_SCRIPT}",
        ],
    )
    monkeypatch.setattr(player, "IPC_PATH", path)
    monkeypatch.setattr(player, "MPV_PROC", proc)
    monkeypatch.setattr(player, "start_splash_screen", _unexpected)
    monkeypatch.setattr(player, "qt_shell_runtime_overlay_toast", _unexpected)
    monkeypatch.setattr(routes.x11_overlay, "start_overlay", _unexpected)
    monkeypatch.setattr(routes, "_native_qt_toast_image_url", _unexpected)
    monkeypatch.setattr(routes, "_x11_overlay_push", _unexpected)
    monkeypatch.setattr(realtime_hub, "subscriber_count", lambda channel: 0)
    monkeypatch.setattr(video_profile, "get_profile", lambda: {})
    monkeypatch.setattr(drm_thumbnail, "prepare_bitmap", _unexpected)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(path)
        yield TestClient(create_app(testing=True)), settings


@pytest.mark.parametrize("endpoint", ["/overlay", "/toast", "/notify"])
def test_paused_drm_aliases_use_one_plain_bitmap_message(monkeypatch, drm, endpoint):
    client, settings = drm
    settings.update(locale="ar", idle_notifications_enabled=False)
    url = "https://example.test/poster?token=secret"
    bitmap = {"path": "/private/test.bgra", "w": 96, "h": 96}
    artwork, commands = [], []
    monkeypatch.setattr(drm_thumbnail, "prepare_bitmap", lambda raw: artwork.append(raw) or bitmap)

    def ipc(path, request, **kwargs):
        assert path == player.IPC_PATH
        commands.append(request["command"])
        return {"error": "success"}

    monkeypatch.setattr(player.mpv_ipc, "mpv_ipc_request", ipc)
    response = client.post(
        endpoint,
        json={
            "title": r"{\an7}Hello",
            "text": "Door\x00 " + url + "\n" + "x" * 900,
            "level": "warn",
            "position": "bottom-center",
            "icon": "camera",
            "image_url": url,
            "link_url": url,
            "link_text": "secret",
            "style": {"ass": r"{\p1}"},
            "duration": 1e308,
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert result["visual_runtime_mode"] == "drm"
    assert result["notification_strategy"] == result["delivery_mode"] == "mpv_osd"
    assert result["delivery_outcome"] == "delivered"
    assert result["notifications_available"] and result["notifications_deliverable"]
    assert result["overlay_subscribers"] == 0
    assert result["duration_ms"] == 30000
    assert result["style"] == {}
    assert artwork == [url]
    (command,) = commands
    assert command[:3] == ["script-message-to", "relaytv_notify", "toast"]
    (encoded,) = command[3:]
    assert "secret" not in encoded
    payload = json.loads(encoded)
    text = payload.pop("text")
    assert text.startswith("Door") and len(text) <= 400
    assert "\x00" not in text and "https:" not in text and "\n" in text
    assert payload == {
        "title": r"{\an7}Hello",
        "duration_ms": 30000,
        "dir": "rtl",
        "locale": "ar",
        "level": "warn",
        "position": "bottom-center",
        "icon": "camera",
        "bitmap": bitmap,
    }


@pytest.mark.parametrize("images", [True, False])
def test_image_only_uses_localized_copy_without_the_url(monkeypatch, drm, images):
    client, settings = drm
    settings["locale"] = "es"
    monkeypatch.setenv("RELAYTV_OVERLAY_TOAST_IMAGES", "1" if images else "0")
    url = "file:///private/secret"
    prepared, sent = [], []
    monkeypatch.setattr(drm_thumbnail, "prepare_bitmap", prepared.append)
    monkeypatch.setattr(player, "send_drm_toast", lambda msg: sent.append(msg) or True)
    response = client.post("/notify", json={"image_url": url, "duration": -1})
    assert response.status_code == 200
    assert prepared == ([url] if images else [])
    (payload,) = sent
    assert payload["text"] == "[imagen]"
    assert payload["duration_ms"] == response.json()["duration_ms"] == 250
    assert "bitmap" not in payload
    assert "secret" not in str(payload) + response.text


def test_internal_toast_uses_same_drm_boundary(monkeypatch, drm):
    sent = []
    monkeypatch.setattr(player, "send_drm_toast", lambda msg: sent.append(msg) or True)
    url = "https://example.test/image?token=private"
    monkeypatch.setenv("RELAYTV_OVERLAY_TOAST_IMAGES", "0")
    outcome = routes._push_overlay_toast(
        title="y" * 800,
        text=r"{\pos(1,2)}Queue\Nadded",
        image_url=url,
        link_url=url,
        style={"path": url},
        duration=120,
        level=url,
        icon=url,
        position=url,
    )
    assert outcome == "mpv_osd"
    assert sent == [
        {
            "title": "y" * 128,
            "text": r"{\pos(1,2)}Queue\Nadded",
            "duration_ms": 30000,
            "level": "info",
            "icon": None,
            "position": "top-left",
            "locale": "en",
            "dir": "ltr",
        }
    ]


def test_literal_ass_like_copy_survives_until_renderer_escaping(monkeypatch, drm):
    client, _ = drm
    sent = []
    monkeypatch.setattr(player, "send_drm_toast", lambda msg: sent.append(msg) or True)
    response = client.post("/notify", json={"text": r"{\p1}"})
    assert response.status_code == 200
    assert [msg["text"] for msg in sent] == [r"{\p1}"]
    response = client.post("/notify", json={"text": "\x00"})
    assert response.status_code == 400
    assert len(sent) == 1


def test_actual_desktop_fallback_keeps_overlay_payload(monkeypatch, drm):
    client, _ = drm
    player.MPV_PROC.args = ["mpv", "--gpu-context=x11egl"]
    monkeypatch.setattr(player, "_has_x11_display", lambda: True)
    monkeypatch.setattr(player, "send_drm_toast", _unexpected)
    monkeypatch.setattr(routes.x11_overlay, "start_overlay", lambda: None)
    monkeypatch.setattr(realtime_hub, "subscriber_count", lambda channel: 1)
    monkeypatch.setattr(routes, "_native_qt_toast_image_url", lambda url, **kw: url)
    sent = []
    monkeypatch.setattr(routes, "_x11_overlay_push", sent.append)
    request = {
        "text": "Camera",
        "position": "bottom-left",
        "duration": 45,
        "style": {"size": 20},
        "link_url": "https://example.test",
        "link_text": "View",
        "image_url": "/thumbs/a.jpg",
    }
    response = client.post("/overlay", json=request)
    assert response.status_code == 200
    result = response.json()
    assert result["notification_strategy"] == result["delivery_mode"] == "overlay"
    assert result["duration_ms"] == 45000
    (payload,) = sent
    assert {key: payload[key] for key in request} == request
    monkeypatch.setattr(routes, "_native_qt_toast_image_url", lambda url, **kw: None)
    response = client.post("/overlay", json={"image_url": "file:///private/secret"})
    assert response.status_code == 200
    assert len(sent) == 2
    assert sent[-1]["text"] == "[image]"
    assert "secret" not in str(sent[-1]) + response.text


def test_notify_keeps_desktop_route_when_drm_starts_during_image_handling(monkeypatch, drm):
    client, _ = drm
    drm_proc = player.MPV_PROC
    desktop_proc = SimpleNamespace(poll=lambda: None, args=["mpv", "--gpu-context=x11egl"])
    monkeypatch.setattr(player, "MPV_PROC", desktop_proc)
    monkeypatch.setattr(player, "_has_x11_display", lambda: True)
    monkeypatch.setattr(routes.x11_overlay, "start_overlay", lambda: None)
    monkeypatch.setattr(realtime_hub, "subscriber_count", lambda channel: 1)
    started, release = Event(), Event()
    desktop, prepared, mpv = [], [], []

    def desktop_image(url, **kwargs):
        started.set()
        assert release.wait(5)
        return url

    monkeypatch.setattr(routes, "_native_qt_toast_image_url", desktop_image)
    monkeypatch.setattr(routes, "_x11_overlay_push", desktop.append)
    monkeypatch.setattr(drm_thumbnail, "prepare_bitmap", prepared.append)
    monkeypatch.setattr(player, "send_drm_toast", lambda payload: mpv.append(payload) or True)
    url = "https://example.test/poster?token=secret"
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, "/notify", json={"image_url": url})
        try:
            assert started.wait(5)
            monkeypatch.setattr(player, "MPV_PROC", drm_proc)
            assert player.drm_notification_ready()
        finally:
            release.set()
        response = pending.result(timeout=5)

    assert response.status_code == 200
    result = response.json()
    assert result["notification_strategy"] == result["delivery_mode"] == "overlay"
    assert result["delivery_outcome"] == "delivered"
    assert not mpv and not prepared
    (payload,) = desktop
    assert payload["image_url"] == url
    assert payload["text"] == "[image]"
    assert "secret" not in response.text


def test_ipc_refusal_is_503_without_desktop_retry(drm):
    client, _ = drm
    # Bound but not listening. Readiness is a hint, only delivery actually connects.
    response = client.post("/toast", json={"text": "Hello"})
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "mpv_osd_delivery_failed"
    assert routes._push_overlay_toast(text="Hello") == "unavailable"


_VIDEO = "https://www.youtube.com/watch?v=abcdefghijk"
_POSTER = "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"


@pytest.fixture
def pending_artwork(drm, monkeypatch, tmp_path):
    """Use the normal lightweight YouTube resolver, cache worker and DRM sender offline."""
    client, settings = drm
    settings["youtube_use_invidious"] = False
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [])
    monkeypatch.setattr(resolver, "youtube_oembed_info", lambda url: {"title": "Night sky"})
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue())
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0)
    monkeypatch.setattr(state, "persist_queue", lambda: None)
    monkeypatch.setattr(player, "prefetch_queue_item_stream", lambda item: None)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda **kw: None)
    monkeypatch.setattr(routes.playback_service, "play_now", _unexpected)
    thumb_cache.stop_worker()
    monkeypatch.setattr(thumb_cache, "_Q", Queue())
    monkeypatch.setattr(thumb_cache, "_INFLIGHT", set())
    monkeypatch.setattr(thumb_cache, "_FAILED_AT", {})
    monkeypatch.setattr(thumb_cache, "_SRC_BY_ID", {})
    monkeypatch.setattr(thumb_cache, "_ALLOW_PRIVATE_BY_ID", {})
    monkeypatch.setattr(thumb_cache, "_LAST_PRUNE_TS", 0.0)
    monkeypatch.setattr(thumb_cache, "THUMB_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(drm_thumbnail, "prepare_bitmap", prepare_bitmap)
    monkeypatch.setattr(drm_thumbnail, "_DIRECTORY", SimpleNamespace(name=str(tmp_path)))
    monkeypatch.setattr(drm_thumbnail, "_FILES", set())
    monkeypatch.setattr(drm_thumbnail, "_schedule_or_release", lambda: True)
    if not shutil.which("ffmpeg"):
        # Still exercise the cache read and bitmap publication on Python-only CI.
        pixels = bytes(drm_thumbnail._WIDTH * drm_thumbnail._HEIGHT * 4)
        monkeypatch.setattr(drm_thumbnail, "_convert", lambda data: pixels)

    started, release, waiting_or_sent, done = Event(), Event(), Event(), Event()
    finished = Event()
    downloads, commands, waits, timeouts = [], [], [], []
    original_wait = thumb_cache._THUMB_FINISHED.wait
    original_release = thumb_cache._release_thumb
    original_toast = routes._push_queue_added_toast

    def download(url, path):
        downloads.append(url)
        started.set()
        if not release.wait(10):
            return False
        shutil.copyfile(Path(player.__file__).parent / "static/brand/banner.png", path)
        return True

    def finish(tid, *, failed):
        original_release(tid, failed=failed)
        finished.set()

    def wait(timeout=None):
        timeouts.append(timeout)
        waiting_or_sent.set()
        notified = original_wait(timeout)
        waits.append(notified)
        return notified

    def ipc(path, request, **kwargs):
        commands.append(request["command"])
        waiting_or_sent.set()
        return {"error": "success"}

    def toast(*args):
        try:
            return original_toast(*args)
        finally:
            done.set()

    monkeypatch.setattr(thumb_cache, "_download_to", download)
    monkeypatch.setattr(thumb_cache, "_release_thumb", finish)
    monkeypatch.setattr(thumb_cache._THUMB_FINISHED, "wait", wait)
    monkeypatch.setattr(player.mpv_ipc, "mpv_ipc_request", ipc)
    monkeypatch.setattr(routes, "_push_queue_added_toast", toast)
    try:
        yield SimpleNamespace(
            client=client,
            started=started,
            release=release,
            finished=finished,
            waiting_or_sent=waiting_or_sent,
            done=done,
            commands=commands,
            waits=waits,
            timeouts=timeouts,
            downloads=downloads,
            cache_file=Path(thumb_cache.local_abs_path(thumb_cache.thumb_id(_POSTER))),
        )
    finally:
        release.set()
        thumb_cache.stop_worker(timeout=5)


@pytest.mark.parametrize(
    "endpoint, outcome",
    [
        ("/queue/add", "success"),
        ("/smart", "success"),
        ("/history/requeue", "success"),
        ("/queue/add", "failure"),
        ("/queue/add", "timeout"),
        ("/queue/add", "disabled"),
    ],
)
def test_queue_toast_pending_artwork(monkeypatch, pending_artwork, endpoint, outcome):
    art = pending_artwork
    request_body = {"url": _VIDEO}
    if endpoint == "/history/requeue":
        # History still advertises the local path after the cache file was evicted.
        local = thumb_cache.local_rel_path(thumb_cache.thumb_id(_POSTER))
        stored = {"url": _VIDEO, "thumbnail": _POSTER, "thumbnail_local": local}
        monkeypatch.setattr(state, "HISTORY", [stored])
        request_body = {"index": 0}
    if outcome == "timeout":
        overlay = import_module("relaytv_app.routes.overlay")
        monkeypatch.setattr(overlay, "_DRM_QUEUE_THUMB_WAIT_SEC", 0.05)
    elif outcome == "failure":
        monkeypatch.setattr(thumb_cache, "_commit_file", lambda *args: False)
    elif outcome == "disabled":
        monkeypatch.setenv("RELAYTV_OVERLAY_TOAST_IMAGES", "0")

    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(art.client.post, endpoint, json=request_body)
        try:
            assert art.started.wait(5)
            assert art.waiting_or_sent.wait(5)
            response = request.result(timeout=1)
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "queued"
            assert body["item"]["title"] == "Night sky"
            assert body["item"]["thumbnail"] == _POSTER
            if endpoint == "/history/requeue":
                assert state.QUEUE[0]["thumbnail_local"] == local
            assert not art.cache_file.exists()
            if outcome in ("timeout", "disabled"):
                assert art.done.wait(1)
            else:
                assert not art.commands, "sent the toast before the pending thumbnail landed"
        finally:
            art.release.set()
    assert art.done.wait(5)
    assert art.finished.wait(5)
    assert art.cache_file.is_file() == (outcome != "failure")
    assert art.downloads == [_POSTER]
    assert art.waits == {"disabled": [], "timeout": [False]}.get(outcome, [True])
    _assert_queue_toast(art.commands, expect_bitmap=outcome == "success")


def _assert_queue_toast(commands, *, expect_bitmap):
    (command,) = commands
    assert command[:3] == ["script-message-to", "relaytv_notify", "toast"]
    (encoded,) = command[3:]
    assert "://" not in encoded and "image_url" not in encoded
    payload = json.loads(encoded)
    assert payload["text"] == "Added to queue: Night sky"
    if expect_bitmap:
        bitmap = payload["bitmap"]
        assert Path(bitmap["path"]).stat().st_size == bitmap["w"] * bitmap["h"] * 4
    else:
        assert "bitmap" not in payload


def test_queue_toast_follows_replacement_artwork_within_original_budget(
    monkeypatch, pending_artwork
):
    art = pending_artwork
    replacement = "https://example.test/replacement.jpg?token=private"
    monkeypatch.setattr(resolver, "ytdlp_info", lambda url: {"thumbnail": replacement})
    fail_first = Event()
    download = thumb_cache._download_to

    def fail_initial_download(url, path):
        if url != _POSTER:
            return download(url, path)
        art.downloads.append(url)
        art.started.set()
        fail_first.wait(10)
        return False

    monkeypatch.setattr(thumb_cache, "_download_to", fail_initial_download)
    try:
        response = art.client.post("/queue/add", json={"url": _VIDEO})
        assert response.status_code == 200
        assert art.started.wait(5) and art.waiting_or_sent.wait(5)
        assert not art.commands
        art.started.clear()
        art.waiting_or_sent.clear()
        # Enrichment claims a different URL while the first download is blocked.
        assert resolver.enrich_item_metadata(state.QUEUE[0])
        assert thumb_cache.thumb_id(replacement) in thumb_cache._INFLIGHT
        # Consume a measurable part of the budget. Events control the interleaving.
        time.sleep(0.05)
        fail_first.set()
        assert art.started.wait(5) and art.waiting_or_sent.wait(5)
        assert not art.commands, "the initial failure discarded pending replacement artwork"
        first, second = art.timeouts
        assert 0 < second <= first - 0.04 and first <= 2.0
    finally:
        fail_first.set()
        art.release.set()
    assert art.done.wait(5)
    assert art.downloads == [_POSTER, replacement]
    assert not art.cache_file.exists()
    assert Path(thumb_cache.local_abs_path(thumb_cache.thumb_id(replacement))).is_file()
    _assert_queue_toast(art.commands, expect_bitmap=True)


def test_public_notify_does_not_wait_for_pending_artwork(pending_artwork):
    art = pending_artwork
    thumb_cache.attach_local_thumbnail({"thumbnail": _POSTER})
    assert art.started.wait(5)
    response = art.client.post("/notify", json={"text": "Door", "image_url": _POSTER})
    assert response.status_code == 200
    assert not art.waits
    assert art.downloads == [_POSTER]
    (command,) = art.commands
    assert "bitmap" not in json.loads(command[3]) and _POSTER not in command[3]


def test_idle_drm_capabilities_and_delivery_follow_splash_settings(monkeypatch, drm, tmp_path):
    client, settings = drm
    monkeypatch.setattr(player, "SPLASH_PROC", player.MPV_PROC)
    monkeypatch.setattr(player, "MPV_PROC", None)
    monkeypatch.setattr(player, "_SPLASH_IPC_DIR", SimpleNamespace(name=str(tmp_path)))
    monkeypatch.setattr(player, "IPC_PATH", str(tmp_path / "playback.sock"))
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "QUEUE", [])
    monkeypatch.setattr(player.mpv_ipc, "mpv_ipc_request", _unexpected)
    monkeypatch.setattr(player, "mpv_get_many", _unexpected)
    monkeypatch.setattr(realtime_hub, "subscriber_count", lambda channel: 2)
    for enabled in (True, False):
        settings["idle_notifications_enabled"] = enabled
        for endpoint in ("/notifications/capabilities", "/runtime/capabilities", "/status"):
            response = client.get(endpoint)
            assert response.status_code == 200
            caps = response.json()
            assert caps["visual_runtime_mode"] == "drm"
            assert caps["notification_strategy"] == "mpv_osd"
            assert not caps["headless_runtime"] and not caps["overlay_only_notifications"]
            assert caps["notifications_available"] is enabled
            assert caps["notifications_deliverable"] is enabled
            if endpoint == "/notifications/capabilities":
                assert caps["overlay_delivery_state"] == (
                    "connected" if enabled else "disconnected"
                )
    response = client.post("/overlay", json={"image_url": "https://example.test/secret"})
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "mpv_osd_unavailable"
    assert routes._push_overlay_toast(text="Hi", image_url="/thumbs/a.jpg") == "unavailable"


def test_no_drm_process_is_unavailable_but_not_headless(monkeypatch, drm):
    client, settings = drm
    monkeypatch.setattr(player, "MPV_PROC", None)
    monkeypatch.setattr(player, "send_drm_toast", _unexpected)
    assert client.post("/notify", json={}).status_code == 400
    response = client.post("/notify", json={"text": "Hello"})
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "mpv_osd_unavailable"

    settings.update(video_mode="auto", idle_notifications_enabled=False)
    monkeypatch.setenv("RELAYTV_MODE", "headless")
    monkeypatch.setattr(routes, "_display_session_available", lambda: False)
    monkeypatch.setattr(player, "_has_x11_display", lambda: False)
    monkeypatch.setattr(player, "_has_wayland_display", lambda: False)
    monkeypatch.delenv("RELAYTV_HOST_SESSION_TYPE", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    response = client.post("/notify", json={"text": "Hello"})
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "headless_runtime"
