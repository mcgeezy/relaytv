# SPDX-License-Identifier: GPL-3.0-only
"""Upload ingestion must not stall the event loop (F08).

Both ingest handlers ran their file writes, fsyncs, JSON session writes, and
cleanup scans directly on the loop. A 4 GiB upload issued roughly 4000 fsyncs
and 4000 session rewrites there, so HTTP controls and realtime subscribers
stopped making progress for the duration.
"""

import asyncio
import inspect
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from relaytv_app import state, upload_store
from relaytv_app.main import create_app
from relaytv_app.routes import uploads


@pytest.fixture
def uploads_root(tmp_path, monkeypatch):
    root = tmp_path / "uploads"
    root.mkdir()
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(root))
    return root


# --- the loop stays free -----------------------------------------------------


def test_no_blocking_io_remains_on_the_event_loop() -> None:
    """Every disk call in an async handler must go through the threadpool."""
    offenders: list[str] = []
    for name in ("ingest_media", "ingest_media_play", "ingest_media_enqueue"):
        handler = getattr(uploads, name)
        if not inspect.iscoroutinefunction(handler):
            continue
        source = inspect.getsource(handler)
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or "run_in_threadpool" in stripped:
                continue
            for call in (
                "os.fsync(",
                "os.makedirs(",
                "os.replace(",
                "upload_store.write_session(",
                "upload_store.write_metadata(",
                "upload_store.cleanup_uploads(",
                "upload_store.delete_upload(",
                "upload_store.progressive_start_ready(",
            ):
                if call in stripped:
                    offenders.append(f"{name}: {stripped}")
    assert not offenders, offenders


def test_cleanup_does_not_delete_an_active_progressive_upload(uploads_root) -> None:
    upload_id = upload_store.new_upload_id()
    meta = {
        "id": upload_id,
        "stored_name": "clip.mp4",
        "filename": "clip.mp4",
        "mime_type": "video/mp4",
        "size_bytes": 0,
        "created_unix": time.time(),
    }
    upload_store.write_metadata(upload_id, meta)
    upload_store.write_session(upload_id, upload_store.new_play_session(meta))
    upload_store.register_active_upload(upload_id)
    try:
        result = upload_store.cleanup_uploads()
        assert result["deleted_uploads"] == 0
        assert upload_store.load_metadata(upload_id) == meta
    finally:
        upload_store.unregister_active_upload(upload_id)

    result = upload_store.cleanup_uploads()
    assert result["deleted_uploads"] == 1
    assert upload_store.load_metadata(upload_id) is None


@pytest.mark.anyio
async def test_active_upload_registration_does_not_block_the_event_loop(
    uploads_root,
    monkeypatch,
) -> None:
    """Drive the real route while cleanup owns the active-upload lock."""
    import httpx

    holder_started = threading.Event()
    holder_acquired = threading.Event()
    holder_release = threading.Event()
    holder_released_before_timeout: list[bool] = []
    cleanup_calls = 0

    def hold_cleanup_lock() -> None:
        if not holder_started.wait(5.0):
            return
        with upload_store._UPLOAD_LOCK:
            holder_acquired.set()
            holder_released_before_timeout.append(holder_release.wait(2.0))

    holder = threading.Thread(target=hold_cleanup_lock, daemon=True)
    holder.start()

    def coordinated_cleanup(settings=None):
        nonlocal cleanup_calls
        cleanup_calls += 1
        if cleanup_calls == 1:
            holder_started.set()
            assert holder_acquired.wait(5.0)
        return {"deleted_uploads": 0, "queue_removed": 0}

    async def fake_play(item, *, mode):
        return dict(item)

    monkeypatch.setattr(upload_store, "cleanup_uploads", coordinated_cleanup)
    monkeypatch.setattr(uploads, "_play_uploaded_item", fake_play)

    transport = httpx.ASGITransport(app=create_app(testing=True))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://tv.local") as client:
            assert (await client.get("/health")).status_code == 200
            response = await asyncio.wait_for(
                client.post(
                    "/ingest/media/play",
                    files={"file": ("clip.mp4", b"q" * 4096, "video/mp4")},
                ),
                timeout=1.5,
            )
            assert holder_acquired.is_set()
            assert holder.is_alive(), "upload waited for cleanup lock release instead of proceeding"
    finally:
        holder_release.set()
        holder.join(timeout=2.0)

    assert not holder.is_alive()
    assert holder_released_before_timeout == [True]
    assert response.status_code == 200, response.text


@pytest.mark.anyio
async def test_health_stays_responsive_while_the_disk_is_slow(uploads_root, monkeypatch) -> None:
    """Run a real upload against a deliberately slow disk and poll /health.

    The write is made genuinely blocking (time.sleep, not asyncio.sleep), so
    this fails by timing out if the write ever runs on the event loop again.
    """
    import httpx

    real_write = uploads._write_chunk

    def _slow_write(handle, chunk, *, sync):
        time.sleep(0.15)
        return real_write(handle, chunk, sync=sync)

    monkeypatch.setattr(uploads, "_write_chunk", _slow_write)

    app = create_app(testing=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://tv.local") as client:
        assert (await client.get("/health")).status_code == 200
        # 6 MiB in 1 MiB chunks: ~0.9s of blocking disk time.
        upload = asyncio.create_task(
            client.post(
                "/ingest/media",
                files={"file": ("clip.mp4", b"q" * (6 * 1024 * 1024), "video/mp4")},
                data={"title": "Clip"},
            )
        )
        await asyncio.sleep(0.2)

        health_latencies: list[float] = []
        for _ in range(5):
            started = time.monotonic()
            response = await asyncio.wait_for(client.get("/health"), timeout=2.0)
            health_latencies.append(time.monotonic() - started)
            assert response.status_code == 200
            await asyncio.sleep(0.05)

        result = await asyncio.wait_for(upload, timeout=30.0)

    assert result.status_code == 200, result.text
    # Each health check must return promptly; a blocked loop would make these
    # wait out the whole upload.
    assert max(health_latencies) < 0.15, health_latencies


@pytest.fixture
def anyio_backend():
    return "asyncio"


# --- durability policy -------------------------------------------------------


def test_sync_cadence_is_batched_not_per_chunk() -> None:
    assert uploads._DURABLE_SYNC_BYTES >= 8 * 1024 * 1024
    assert uploads._DURABLE_SYNC_SEC >= 1.0


def test_write_chunk_only_syncs_when_asked(tmp_path) -> None:
    synced: list[int] = []
    real_fsync = os.fsync
    path = tmp_path / "f.bin"

    def _counting_fsync(fd):
        synced.append(fd)
        return real_fsync(fd)

    with open(path, "wb") as handle:
        uploads.os.fsync = _counting_fsync
        try:
            uploads._write_chunk(handle, b"abc", sync=False)
            assert synced == []
            uploads._write_chunk(handle, b"def", sync=True)
            assert len(synced) == 1
        finally:
            uploads.os.fsync = real_fsync

    assert path.read_bytes() == b"abcdef"


def test_empty_final_chunk_still_syncs(tmp_path) -> None:
    """The end-of-upload sync is written as a zero-length flush."""
    synced: list[int] = []
    real_fsync = os.fsync

    with open(tmp_path / "f.bin", "wb") as handle:
        uploads.os.fsync = lambda fd: synced.append(fd) or real_fsync(fd)
        try:
            uploads._write_chunk(handle, b"", sync=True)
        finally:
            uploads.os.fsync = real_fsync

    assert len(synced) == 1


# --- behavior preserved ------------------------------------------------------


def _upload(client, payload: bytes, endpoint: str = "/ingest/media"):
    return client.post(
        endpoint,
        files={"file": ("clip.mp4", payload, "video/mp4")},
        data={"title": "Clip"},
    )


def test_upload_still_stores_the_file(uploads_root) -> None:
    client = TestClient(create_app(testing=True))
    payload = b"\x00\x01" * 4096

    response = _upload(client, payload)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    served = client.get(body["url"].replace("http://testserver", ""))
    assert served.status_code == 200
    assert served.content == payload


def test_size_limit_is_still_enforced(uploads_root, monkeypatch) -> None:
    monkeypatch.setattr(upload_store, "max_upload_bytes", lambda settings: 1024)
    client = TestClient(create_app(testing=True))

    response = _upload(client, b"x" * 4096)

    assert response.status_code == 413


def test_partial_file_is_removed_when_the_upload_fails(uploads_root, monkeypatch) -> None:
    monkeypatch.setattr(upload_store, "max_upload_bytes", lambda settings: 1024)
    client = TestClient(create_app(testing=True))

    _upload(client, b"x" * 4096)

    leftovers = [p for p in uploads_root.rglob("*.part")]
    assert leftovers == [], leftovers


def test_empty_upload_is_rejected(uploads_root) -> None:
    client = TestClient(create_app(testing=True))
    assert _upload(client, b"").status_code == 400


def test_unsupported_type_is_rejected(uploads_root) -> None:
    client = TestClient(create_app(testing=True))
    response = client.post(
        "/ingest/media",
        files={"file": ("x.txt", b"hello", "text/plain")},
        data={"title": "x"},
    )
    assert response.status_code == 400


def test_large_upload_does_not_sync_per_chunk(uploads_root, monkeypatch) -> None:
    """The cost this PR removes, measured rather than asserted in prose."""
    syncs: list[int] = []
    real = uploads._write_chunk

    def _counting(handle, chunk, *, sync):
        if sync:
            syncs.append(len(chunk))
        return real(handle, chunk, sync=sync)

    monkeypatch.setattr(uploads, "_write_chunk", _counting)
    client = TestClient(create_app(testing=True))

    # 8 MiB in 1 MiB chunks: eight chunks, well under the batch threshold.
    _upload(client, b"z" * (8 * 1024 * 1024))

    # Only the final flush syncs, instead of one sync per chunk.
    assert len(syncs) == 1, f"expected a single durable sync, got {len(syncs)}"


def test_progressive_session_still_written_on_state_changes() -> None:
    """Batching the heartbeat must not batch the state transitions."""
    source = inspect.getsource(uploads.ingest_media_play)
    # Each transition writes the session immediately, off the loop.
    for marker in (
        "mark_session_progressive_started",
        "mark_session_fallback",
        "mark_session_complete",
    ):
        index = source.index(marker)
        following = source[index : index + 400]
        assert "write_session" in following, f"{marker} does not persist immediately"


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["ingest_media", "ingest_media_play", "ingest_media_play_setup"])
async def test_cancelled_ingest_shields_finally_cleanup_and_closes_handles(
    uploads_root, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    import anyio
    from types import SimpleNamespace

    opened_handles: list[object] = []
    real_open_temp = uploads._open_temp_upload_file
    real_open_bin = uploads._open_binary_write

    def _track_temp(target_dir: str):
        fh, path = real_open_temp(target_dir)
        opened_handles.append(fh)
        return fh, path

    def _track_bin(path: str):
        fh = real_open_bin(path)
        opened_handles.append(fh)
        return fh

    monkeypatch.setattr(uploads, "_open_temp_upload_file", _track_temp)
    monkeypatch.setattr(uploads, "_open_binary_write", _track_bin)

    ready_to_cancel = anyio.Event()
    file_closed = False

    class _InterruptibleUploadFile:
        filename = "aborted.mp4"
        content_type = "video/mp4"

        def __init__(self) -> None:
            self._reads = 0

        async def read(self, _size: int = -1) -> bytes:
            self._reads += 1
            if self._reads == 1:
                return b"x" * 4096
            ready_to_cancel.set()
            await anyio.sleep(30)
            return b""

        async def close(self) -> None:
            nonlocal file_closed
            file_closed = True

    if mode == "ingest_media_play_setup":
        setup_entered = threading.Event()
        setup_release = threading.Event()

        def _blocking_write_session(upload_id: str, session: dict) -> None:
            setup_entered.set()
            setup_release.wait(2.0)

        monkeypatch.setattr(upload_store, "write_session", _blocking_write_session)

    fake_request = SimpleNamespace(
        url_for=lambda _name, upload_id, filename: f"http://tv.local/media/uploads/{upload_id}/{filename}"
    )
    fake_file = _InterruptibleUploadFile()

    async def _run_handler() -> None:
        if mode == "ingest_media":
            await uploads.ingest_media(fake_request, file=fake_file, title="Aborted")
        else:
            await uploads.ingest_media_play(fake_request, file=fake_file, title="Aborted")

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_run_handler)
            if mode == "ingest_media_play_setup":
                while not setup_entered.is_set():
                    await anyio.sleep(0.005)
                tg.cancel_scope.cancel()
                setup_release.set()
            else:
                await ready_to_cancel.wait()
                tg.cancel_scope.cancel()
    finally:
        if mode == "ingest_media_play_setup":
            setup_release.set()

    assert file_closed is True
    if mode != "ingest_media_play_setup":
        assert len(opened_handles) == 1
        assert opened_handles[0].closed is True
    assert list(uploads_root.rglob("*.part")) == []
    assert list(uploads_root.iterdir()) == []
    assert upload_store._ACTIVE_UPLOADS == set()
    assert upload_store._INFLIGHT_UPLOADS == {}


# --- SEC-11: pre-spool Content-Length, disk floor, concurrency & aggregate quota ---


@pytest.mark.parametrize("endpoint", ["/ingest/media", "/ingest/media/enqueue", "/ingest/media/play"])
def test_oversized_content_length_rejected_before_multipart_spool(
    uploads_root, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    from starlette.requests import Request as StarletteRequest

    monkeypatch.setattr(upload_store, "max_upload_bytes", lambda _settings=None: 1024)

    async def _forbid_form(self, *_args, **_kwargs):
        raise AssertionError("Request.form() must not spool oversized uploads to /tmp")

    monkeypatch.setattr(StarletteRequest, "form", _forbid_form)

    client = TestClient(create_app(testing=True))
    oversized = 1024 + (2 * 1024 * 1024)
    response = client.post(
        endpoint,
        content=b"0" * 64,
        headers={
            "Content-Type": "multipart/form-data; boundary=----RelayTVTest",
            "Content-Length": str(oversized),
        },
    )

    assert response.status_code == 413
    assert getattr(upload_store, "_INFLIGHT_UPLOADS", {}) == {}


def test_low_free_disk_floor_rejects_precheck_and_mid_upload(
    uploads_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections import namedtuple
    from starlette.requests import Request as StarletteRequest

    usage = namedtuple("usage", ["total", "used", "free"])
    floor = (
        upload_store.min_free_disk_bytes()
        if hasattr(upload_store, "min_free_disk_bytes")
        else 256 * 1024 * 1024
    )
    assert floor >= 64 * 1024 * 1024

    # 1. Pre-check rejects before multipart parsing/spooling when free space is below floor.
    monkeypatch.setattr(
        upload_store.shutil,
        "disk_usage",
        lambda _path: usage(total=10 * floor, used=9 * floor, free=max(0, floor - 1024)),
    )
    form_called = False
    orig_form = StarletteRequest.form

    async def _spy_form(self, *args, **kwargs):
        nonlocal form_called
        form_called = True
        return await orig_form(self, *args, **kwargs)

    monkeypatch.setattr(StarletteRequest, "form", _spy_form)

    client = TestClient(create_app(testing=True))
    resp = _upload(client, b"a" * 4096)
    assert resp.status_code == 507
    assert form_called is False
    assert upload_store._INFLIGHT_UPLOADS == {}

    # 2. Mid-upload disk drop below floor rejects cleanly and removes .part file.
    monkeypatch.setattr(StarletteRequest, "form", orig_form)
    calls = 0

    def _dropping_disk_usage(_path):
        nonlocal calls
        calls += 1
        if calls == 1:
            return usage(total=10 * floor, used=0, free=5 * floor)
        return usage(total=10 * floor, used=10 * floor, free=max(0, floor - 1024))

    monkeypatch.setattr(upload_store.shutil, "disk_usage", _dropping_disk_usage)
    resp2 = _upload(client, b"b" * 4096)
    assert resp2.status_code == 507
    assert list(uploads_root.rglob("*.part")) == []
    assert upload_store._INFLIGHT_UPLOADS == {}


@pytest.mark.anyio
async def test_concurrent_upload_limit_rejects_excess_and_releases_slots(
    uploads_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    cap = (
        upload_store.max_concurrent_uploads()
        if hasattr(upload_store, "max_concurrent_uploads")
        else 4
    )
    assert cap == 4

    entered_lock = threading.Lock()
    entered_count = 0
    all_entered = threading.Event()
    release = threading.Event()
    real_write = uploads._write_chunk

    def _blocking_write(handle, chunk, *, sync):
        nonlocal entered_count
        if chunk:
            with entered_lock:
                entered_count += 1
                if entered_count >= cap:
                    all_entered.set()
            assert release.wait(timeout=5.0)
        return real_write(handle, chunk, sync=sync)

    monkeypatch.setattr(uploads, "_write_chunk", _blocking_write)
    if hasattr(upload_store, "free_disk_bytes"):
        monkeypatch.setattr(
            upload_store, "free_disk_bytes", lambda: 10 * 1024 * 1024 * 1024
        )

    transport = httpx.ASGITransport(app=create_app(testing=True))
    async with httpx.AsyncClient(transport=transport, base_url="http://tv.local") as client:
        tasks = [
            asyncio.create_task(
                client.post(
                    "/ingest/media",
                    files={"file": (f"clip{i}.mp4", b"v" * 2048, "video/mp4")},
                )
            )
            for i in range(cap)
        ]
        try:
            deadline = time.monotonic() + 5.0
            while not all_entered.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert all_entered.is_set(), f"only {entered_count}/{cap} uploads entered write"

            rejected = await asyncio.wait_for(
                client.post(
                    "/ingest/media",
                    files={"file": ("extra.mp4", b"v" * 2048, "video/mp4")},
                ),
                timeout=2.0,
            )
            assert rejected.status_code == 429
        finally:
            release.set()

        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)
        assert [r.status_code for r in results] == [200] * cap
        assert upload_store._INFLIGHT_UPLOADS == {}

        # Slot release allows new uploads immediately.
        monkeypatch.setattr(uploads, "_write_chunk", real_write)
        after = await client.post(
            "/ingest/media",
            files={"file": ("after.mp4", b"v" * 2048, "video/mp4")},
        )
        assert after.status_code == 200
        assert upload_store._INFLIGHT_UPLOADS == {}


@pytest.mark.anyio
async def test_concurrent_uploads_enforce_aggregate_byte_quota(
    uploads_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    monkeypatch.setattr(upload_store, "max_upload_bytes", lambda _settings=None: 64 * 1024)
    if hasattr(upload_store, "free_disk_bytes"):
        monkeypatch.setattr(
            upload_store, "free_disk_bytes", lambda: 10 * 1024 * 1024 * 1024
        )

    first_in_write = threading.Event()
    release_first = threading.Event()
    real_write = uploads._write_chunk

    def _gated_write(handle, chunk, *, sync):
        if chunk and not first_in_write.is_set():
            first_in_write.set()
            assert release_first.wait(timeout=5.0)
        return real_write(handle, chunk, sync=sync)

    monkeypatch.setattr(uploads, "_write_chunk", _gated_write)

    payload = b"m" * (40 * 1024)  # 40 KiB each -> 80 KiB aggregate > 64 KiB cap
    transport = httpx.ASGITransport(app=create_app(testing=True))
    async with httpx.AsyncClient(transport=transport, base_url="http://tv.local") as client:
        first_task = asyncio.create_task(
            client.post(
                "/ingest/media",
                files={"file": ("first.mp4", payload, "video/mp4")},
            )
        )
        try:
            deadline = time.monotonic() + 5.0
            while not first_in_write.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert first_in_write.is_set()

            second = await asyncio.wait_for(
                client.post(
                    "/ingest/media",
                    files={"file": ("second.mp4", payload, "video/mp4")},
                ),
                timeout=2.0,
            )
            assert second.status_code == 413
        finally:
            release_first.set()

        first = await asyncio.wait_for(first_task, timeout=10.0)
        assert first.status_code == 200
        assert upload_store._INFLIGHT_UPLOADS == {}

        # Once the first upload finishes, the second upload now fits.
        monkeypatch.setattr(uploads, "_write_chunk", real_write)
        retry = await client.post(
            "/ingest/media",
            files={"file": ("second.mp4", payload, "video/mp4")},
        )
        assert retry.status_code == 200
        assert upload_store._INFLIGHT_UPLOADS == {}

    # Chunked / undeclared Content-Length uploads also enforce aggregate written bytes.
    upload_store.reserve_upload_slot("chunked-a", expected_bytes=0, max_bytes=64 * 1024)
    upload_store.reserve_upload_slot("chunked-b", expected_bytes=0, max_bytes=64 * 1024)
    try:
        upload_store.record_upload_progress("chunked-a", 40 * 1024, max_bytes=64 * 1024)
        with pytest.raises(uploads.HTTPException) as exc:
            upload_store.record_upload_progress("chunked-b", 40 * 1024, max_bytes=64 * 1024)
        assert exc.value.status_code == 413
    finally:
        upload_store.release_upload_slot("chunked-a")
        upload_store.release_upload_slot("chunked-b")
    assert upload_store._INFLIGHT_UPLOADS == {}


def test_low_disk_admission_reclaims_expired_uploads_before_rejecting(
    uploads_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    expired_id = upload_store.new_upload_id()
    meta = {
        "id": expired_id,
        "stored_name": "old.mp4",
        "filename": "old.mp4",
        "mime_type": "video/mp4",
        "created_unix": 1.0,
        "size_bytes": 8192,
    }
    upload_store.write_metadata(expired_id, meta)
    expired_file = Path(upload_store.stored_file_path(meta))
    expired_file.write_bytes(b"x" * 8192)

    floor = upload_store.min_free_disk_bytes()
    monkeypatch.setattr(
        upload_store,
        "free_disk_bytes",
        lambda: floor + (0 if expired_file.exists() else 8192),
    )

    client = TestClient(create_app(testing=True))
    resp = client.post(
        "/ingest/media",
        files={"file": ("fresh.mp4", b"y" * 200, "video/mp4")},
    )

    assert resp.status_code == 200, resp.text
    assert not expired_file.exists()
    assert upload_store._INFLIGHT_UPLOADS == {}


def test_chunked_upload_rejected_before_spool_when_quota_is_full(
    uploads_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.requests import Request as StarletteRequest

    quota = 64 * 1024
    monkeypatch.setattr(upload_store, "max_upload_bytes", lambda _settings=None: quota)
    monkeypatch.setattr(upload_store, "free_disk_bytes", lambda: 10 * 1024 * 1024 * 1024)

    form_called = False
    orig_form = StarletteRequest.form

    async def _spy_form(self, *args, **kwargs):
        nonlocal form_called
        form_called = True
        return await orig_form(self, *args, **kwargs)

    monkeypatch.setattr(StarletteRequest, "form", _spy_form)

    upload_store.reserve_upload_slot("full-slot", expected_bytes=quota, max_bytes=quota)
    try:
        boundary = "----RelayTVChunkedFullQuota"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="clip.mp4"\r\n'
            "Content-Type: video/mp4\r\n\r\n"
            + ("z" * 128)
            + f"\r\n--{boundary}--\r\n"
        ).encode("utf-8")

        client = TestClient(create_app(testing=True))
        resp = client.post(
            "/ingest/media",
            content=iter([body]),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        assert resp.status_code == 413, resp.text
        assert form_called is False
    finally:
        upload_store.release_upload_slot("full-slot")

    assert upload_store._INFLIGHT_UPLOADS == {}


@pytest.mark.parametrize("standalone", [False, True])
def test_upload_pruning_checks_disk_once_outside_queue_lock(uploads_root, monkeypatch, standalone):
    live, evicted, missing = [upload_store.new_upload_id() for _ in range(3)]
    for uid, age in [(live, 0), (evicted, 10)]:
        upload_store.write_metadata(uid, {
            "id": uid, "stored_name": "clip.mp4", "created_unix": time.time() - age,
        })
        (uploads_root / uid / "clip.mp4").write_bytes(b"x")
    kept = [
        {"upload_id": live},
        {"url": upload_store.upload_public_path(live, "clip.mp4")},
        {"url": upload_store.upload_public_path(missing, "remote.mp4"), "peer_hosted": True},
        {"url": "https://example.org/other"},
    ]
    queue = [*kept, {"upload_id": evicted}, {"url": upload_store.upload_public_path(missing, "x")}]
    monkeypatch.setattr(state, "QUEUE", queue)
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    persisted = []
    monkeypatch.setattr(state, "persist_queue_payload", persisted.append)
    monkeypatch.setattr(upload_store, "max_upload_bytes", lambda _: 1)
    reads = []
    load = upload_store.load_metadata

    def read(uid):
        assert not state.QUEUE_LOCK.locked()
        reads.append(uid)
        return load(uid)

    monkeypatch.setattr(upload_store, "load_metadata", read)
    if standalone:
        result = upload_store._prune_missing_upload_refs()
        assert result["queue_removed"] == 1
        kept.append({"upload_id": evicted})
        assert sorted(reads) == sorted([live, evicted, missing])
    else:
        result = upload_store.cleanup_uploads()
        assert result == {"deleted_uploads": 1, "queue_removed": 2}
        assert sorted(reads) == sorted([live, evicted])
    assert queue == kept
    assert persisted[0]["queue"] == kept


def test_cleanup_preserves_upload_enqueued_during_scan(uploads_root, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    queue = [{"upload_id": upload_store.new_upload_id()}]
    monkeypatch.setattr(state, "QUEUE", queue)
    monkeypatch.setattr(state, "persist_queue_payload", lambda _: None)
    scanned, release = threading.Event(), threading.Event()
    scan = upload_store.list_upload_metadata

    def paused_scan():
        metas = scan()
        scanned.set()
        assert release.wait(5)
        return metas

    monkeypatch.setattr(upload_store, "list_upload_metadata", paused_scan)
    with ThreadPoolExecutor(1) as pool:
        cleanup = pool.submit(upload_store.cleanup_uploads)
        try:
            assert scanned.wait(3)
            uid = upload_store.new_upload_id()
            upload_store.write_metadata(uid, {"id": uid, "stored_name": "new.mp4"})
            (uploads_root / uid / "new.mp4").write_bytes(b"x")
            with state.QUEUE_LOCK:
                queue.append({"upload_id": uid})
        finally:
            release.set()
        assert cleanup.result(timeout=3)["queue_removed"] == 1
    assert queue == [{"upload_id": uid}]


def test_non_upload_url_skips_parsing(monkeypatch):
    parsed = []
    original = upload_store.urlparse
    monkeypatch.setattr(upload_store, "urlparse", lambda raw: parsed.append(raw) or original(raw))
    assert not upload_store.is_upload_url("https://example.org/movie.mp4")
    assert parsed == []
    assert not upload_store.is_upload_url("https://example.org/?url=/media/uploads/")
    assert upload_store.is_upload_url("https://example.org/media/uploads/id/x")
    assert len(parsed) == 2
