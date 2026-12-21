# SPDX-License-Identifier: GPL-3.0-only
"""Uploaded video/audio media ingest, progressive play, and upload lifecycle routes."""

import shutil
import pytest
from fastapi.testclient import TestClient
from relaytv_app.main import create_app
from relaytv_app import routes
from relaytv_app import upload_store

pytestmark = pytest.mark.native


def test_ingest_media_round_trip_and_enqueue(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post(
        "/ingest/media",
        data={"title": "Shared Clip"},
        files={"file": ("clip.mp4", b"video-bytes", "video/mp4")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["item"]["provider"] == "upload"
    assert body["item"]["title"] == "Shared Clip"
    assert body["item"]["size_bytes"] == len(b"video-bytes")
    assert body["url"].endswith(".mp4")

    fetch = client.get(body["media_path"])
    assert fetch.status_code == 200
    assert fetch.content == b"video-bytes"

    queued = client.post("/enqueue", json={"url": body["url"]})
    assert queued.status_code == 200
    queued_body = queued.json()
    assert queued_body["item"]["provider"] == "upload"
    assert queued_body["item"]["title"] == "Shared Clip"
    assert queued_body["queue_length"] == 1


def test_ingest_audio_round_trip_and_enqueue(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post(
        "/ingest/media",
        data={"title": "Shared Audio"},
        files={"file": ("clip.mp3", b"audio-bytes", "audio/mpeg")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["item"]["provider"] == "upload"
    assert body["item"]["title"] == "Shared Audio"
    assert body["item"]["mime_type"] == "audio/mpeg"
    assert body["item"]["size_bytes"] == len(b"audio-bytes")
    assert body["url"].endswith(".mp3")

    fetch = client.get(body["media_path"])
    assert fetch.status_code == 200
    assert fetch.content == b"audio-bytes"

    queued = client.post("/enqueue", json={"url": body["url"]})
    assert queued.status_code == 200
    queued_body = queued.json()
    assert queued_body["item"]["provider"] == "upload"
    assert queued_body["item"]["mime_type"] == "audio/mpeg"
    assert queued_body["queue_length"] == 1


def test_ingest_m4a_round_trip_and_enqueue(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post(
        "/ingest/media",
        data={"title": "Shared M4A"},
        files={"file": ("clip.m4a", b"audio-bytes", "audio/m4a")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["item"]["provider"] == "upload"
    assert body["item"]["title"] == "Shared M4A"
    assert body["item"]["mime_type"] == "audio/m4a"
    assert body["url"].endswith(".m4a")

    queued = client.post("/enqueue", json={"url": body["url"]})
    assert queued.status_code == 200
    queued_body = queued.json()
    assert queued_body["item"]["provider"] == "upload"
    assert queued_body["item"]["mime_type"] == "audio/m4a"
    assert queued_body["queue_length"] == 1


def test_ingest_audio_ogg_round_trip_and_enqueue(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post(
        "/ingest/media",
        data={"title": "Shared OGG"},
        files={"file": ("clip.ogg", b"audio-bytes", "audio/ogg")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["item"]["provider"] == "upload"
    assert body["item"]["mime_type"] == "audio/ogg"
    assert body["url"].endswith(".ogg")


def test_ingest_audio_octet_stream_uses_allowed_extension(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post(
        "/ingest/media",
        data={"title": "Generic M4A"},
        files={"file": ("clip.m4a", b"audio-bytes", "application/octet-stream")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["item"]["provider"] == "upload"
    assert body["item"]["mime_type"] == "application/octet-stream"
    assert body["url"].endswith(".m4a")


def test_ingest_media_enqueue_single_call(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post(
        "/ingest/media/enqueue",
        data={"title": "Queued Clip"},
        files={"file": ("clip.mp4", b"video-bytes", "video/mp4")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["action"] == "enqueue"
    assert body["item"]["provider"] == "upload"
    assert body["result"]["status"] == "queued"
    assert body["result"]["item"]["provider"] == "upload"
    assert body["result"]["queue_length"] == 1


def test_ingest_media_rejects_unsupported_type(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post(
        "/ingest/media",
        files={"file": ("clip.mov", b"video-bytes", "video/quicktime")},
    )

    assert response.status_code == 400
    assert "Unsupported media type" in response.json()["detail"]


def test_ingest_media_rejects_empty_upload(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post(
        "/ingest/media",
        files={"file": ("clip.mp4", b"", "video/mp4")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Uploaded media is empty"


def test_play_now_accepts_uploaded_media_url(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: None)

    captured: dict[str, object] = {}

    def fake_play_item(url, use_resolver=True, cec=False, clear_queue=False, mode="play_now"):
        captured["url"] = url
        return {"url": url, "provider": "upload", "title": "Shared Clip"}

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    app = create_app(testing=True)
    client = TestClient(app)

    created = client.post(
        "/ingest/media",
        data={"title": "Shared Clip"},
        files={"file": ("clip.mp4", b"video-bytes", "video/mp4")},
    ).json()

    response = client.post("/play_now", json={"url": created["url"]})

    assert response.status_code == 200
    assert captured["url"] == created["url"]
    assert response.json()["now_playing"]["provider"] == "upload"


def test_play_now_accepts_uploaded_audio_url(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: None)

    captured: dict[str, object] = {}

    def fake_play_item(url, use_resolver=True, cec=False, clear_queue=False, mode="play_now"):
        captured["url"] = url
        return {
            "url": url,
            "provider": "upload",
            "title": "Shared Audio",
            "mime_type": "audio/mpeg",
        }

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    app = create_app(testing=True)
    client = TestClient(app)

    created = client.post(
        "/ingest/media",
        data={"title": "Shared Audio"},
        files={"file": ("clip.mp3", b"audio-bytes", "audio/mpeg")},
    ).json()

    response = client.post("/play_now", json={"url": created["url"]})

    assert response.status_code == 200
    assert captured["url"] == created["url"]
    assert response.json()["now_playing"]["provider"] == "upload"


def test_upload_items_mark_unavailable_after_removal(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "HISTORY", [], raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    created = client.post(
        "/ingest/media",
        data={"title": "Clip"},
        files={"file": ("clip.mp4", b"video-bytes", "video/mp4")},
    ).json()
    item = dict(created["item"])
    routes.state.QUEUE[:] = [dict(item)]
    routes.state.HISTORY[:] = [dict(item)]

    shutil.rmtree(upload_store.upload_dir(created["media_id"]))

    queue_response = client.get("/queue")
    assert queue_response.status_code == 200
    assert queue_response.json()["queue"][0]["available"] is False

    history_response = client.get("/history")
    assert history_response.status_code == 200
    assert history_response.json()["history"][0]["available"] is False


def test_enqueue_stale_uploaded_media_returns_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)

    app = create_app(testing=True)
    client = TestClient(app)

    created = client.post(
        "/ingest/media",
        data={"title": "Clip"},
        files={"file": ("clip.mp4", b"video-bytes", "video/mp4")},
    ).json()

    shutil.rmtree(upload_store.upload_dir(created["media_id"]))

    response = client.post("/enqueue", json={"url": created["url"]})

    assert response.status_code == 410
    assert response.json()["detail"] == "Uploaded media expired or removed"


def test_ingest_media_play_starts_progressively(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setenv("RELAYTV_UPLOAD_PROGRESSIVE_MP4_READY_MB", "1")
    monkeypatch.setenv("RELAYTV_UPLOAD_PROGRESSIVE_MIN_THROUGHPUT_KBPS", "1")
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)

    captured: dict[str, object] = {}
    toasts: list[dict[str, object]] = []

    def fake_play_item(item, use_resolver=True, cec=False, clear_queue=False, mode="play_now"):
        captured["item"] = dict(item)
        captured["mode"] = mode
        return {"url": item["url"], "provider": "upload", "title": item["title"]}

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: toasts.append(dict(kwargs)))

    app = create_app(testing=True)
    client = TestClient(app)

    payload = (
        b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
        + (b"x" * 1024)
        + b"moov"
        + (b"y" * (2 * 1024 * 1024))
    )
    response = client.post(
        "/ingest/media/play",
        data={"title": "Shared Clip"},
        files={"file": ("clip.mp4", payload, "video/mp4")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["playback_mode"] == "progressive"
    assert body["now_playing"]["provider"] == "upload"
    assert body["fallback_reason"] == ""
    assert captured["mode"] == "ingest_media_play"
    assert str(captured["item"]["_local_stream_path"]).endswith(".mp4")
    assert toasts == []


def test_ingest_media_play_falls_back_to_full_upload_with_toast(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setenv("RELAYTV_UPLOAD_PROGRESSIVE_MP4_READY_MB", "1")
    monkeypatch.setenv("RELAYTV_UPLOAD_PROGRESSIVE_MIN_THROUGHPUT_KBPS", "1")
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)

    captured: dict[str, object] = {}
    toasts: list[dict[str, object]] = []

    def fake_play_item(item, use_resolver=True, cec=False, clear_queue=False, mode="play_now"):
        captured["item"] = dict(item)
        captured["mode"] = mode
        return {"url": item["url"], "provider": "upload", "title": item["title"]}

    def fake_progressive_start_ready(meta: dict, session: dict) -> tuple[bool, str]:
        if int(session.get("bytes_received") or 0) >= int(
            session.get("ready_threshold_bytes") or 0
        ):
            return False, "probe_failed"
        return False, "buffering"

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: toasts.append(dict(kwargs)))
    monkeypatch.setattr(upload_store, "progressive_start_ready", fake_progressive_start_ready)

    app = create_app(testing=True)
    client = TestClient(app)

    payload = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + (b"x" * (2 * 1024 * 1024))
    response = client.post(
        "/ingest/media/play",
        data={"title": "Shared Clip"},
        files={"file": ("clip.mp4", payload, "video/mp4")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["playback_mode"] == "full_upload"
    assert body["fallback_reason"] == "probe_failed"
    assert body["now_playing"]["provider"] == "upload"
    assert captured["mode"] == "ingest_media_play"
    assert len(toasts) == 1
    assert "Waiting for full file" in str(toasts[0].get("text") or "")


def test_ingest_canonicalizes_spoofed_mime_and_serves_nosniff(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(
        upload_store,
        "progressive_start_ready",
        lambda meta, session: (False, "waiting_for_upload"),
    )
    monkeypatch.setattr(
        routes.player,
        "play_item",
        lambda item, *_a, **_kw: {"url": item["url"], "provider": "upload", "title": item["title"]},
    )

    client = TestClient(create_app(testing=True))

    for endpoint in ("/ingest/media", "/ingest/media/play"):
        for filename, spoofed_mime, expected_mime in (
            ("exploit.mp4", "text/html; charset=utf-8", "video/mp4"),
            ("vector.webm", "image/svg+xml", "video/webm"),
            ("script.mp3", "application/javascript", "audio/mpeg"),
        ):
            resp = client.post(
                endpoint,
                data={"title": "Spoof Test"},
                files={"file": (filename, b"<script>alert(1)</script>", spoofed_mime)},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["item"]["mime_type"] == expected_mime
            saved_meta = upload_store.load_metadata(body["media_id"])
            assert saved_meta is not None
            assert saved_meta["mime_type"] == expected_mime

            served = client.get(body["media_path"])
            assert served.status_code == 200
            assert served.headers["content-type"].split(";", 1)[0].strip() == expected_mime
            assert served.headers.get("x-content-type-options") == "nosniff"

    # Re-validate on serve even if persisted meta.json on disk contains a poisoned MIME type.
    poisoned_id = upload_store.new_upload_id()
    poisoned_dir = uploads_dir / poisoned_id
    poisoned_dir.mkdir(parents=True, exist_ok=True)
    (poisoned_dir / "legacy.mp4").write_bytes(b"<html>legacy</html>")
    upload_store.write_metadata(
        poisoned_id,
        {
            "id": poisoned_id,
            "filename": "legacy.mp4",
            "public_name": "legacy.mp4",
            "stored_name": "legacy.mp4",
            "title": "Legacy",
            "mime_type": "text/html",
            "size_bytes": 19,
        },
    )
    served_poisoned = client.get(f"/media/uploads/{poisoned_id}/legacy.mp4")
    assert served_poisoned.status_code == 200
    assert served_poisoned.headers["content-type"].split(";", 1)[0].strip() == "video/mp4"
    assert served_poisoned.headers.get("x-content-type-options") == "nosniff"

    # Extensionless poisoned metadata falls back to application/octet-stream with nosniff.
    raw_id = upload_store.new_upload_id()
    raw_dir = uploads_dir / raw_id
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "blob").write_bytes(b"<html>blob</html>")
    upload_store.write_metadata(
        raw_id,
        {
            "id": raw_id,
            "filename": "blob",
            "public_name": "blob",
            "stored_name": "blob",
            "title": "Blob",
            "mime_type": "text/html",
            "size_bytes": 17,
        },
    )
    served_raw = client.get(f"/media/uploads/{raw_id}/blob")
    assert served_raw.status_code == 200
    assert served_raw.headers["content-type"].split(";", 1)[0].strip() == "application/octet-stream"
    assert served_raw.headers.get("x-content-type-options") == "nosniff"
