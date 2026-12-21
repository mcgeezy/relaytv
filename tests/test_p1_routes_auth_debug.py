# SPDX-License-Identifier: GPL-3.0-only
"""Focused regression & revert-proof tests for P1 routes, auth, and debug fixes."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from relaytv_app import api_auth, debug, i18n, playback_service, player, postlive_relay, public_media, routes, state, upload_store
from relaytv_app.integrations import browse_service, plex_service
from relaytv_app.integrations.plex_client import PlexStreamResponse
from relaytv_app.main import create_app
from relaytv_app.realtime import OVERLAY_CHANNEL, SUBPROTOCOL, UI_CHANNEL, realtime_hub
from relaytv_app.routes import browse as browse_routes
from relaytv_app.routes import idle as idle_routes
from relaytv_app.routes import playback as playback_routes
from relaytv_app.routes import plex as plex_routes
from relaytv_app.routes import realtime as realtime_routes
from relaytv_app.routes import uploads as upload_routes
from smoke_support import _patch_relay_popen


# ---------------------------------------------------------------------------
# API-2: Event-loop non-blocking for postlive_stream & ingest_media_play
# ---------------------------------------------------------------------------


def test_postlive_stream_offloads_blocking_spool_reads_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    procs = _patch_relay_popen(monkeypatch)
    session = postlive_relay.create_session("https://youtube.com/watch?v=x", "best", ("yt-dlp",))
    with open(session.spool_path, "wb") as handle:
        handle.write(b"mkv-payload")
    procs[-1].returncode = 0

    read_entered = threading.Event()
    release_read = threading.Event()
    real_open = open

    class _BlockingSpool:
        def __init__(self, raw_file):
            self._raw = raw_file
            self._blocked_once = False

        def read(self, size: int = -1) -> bytes:
            if not self._blocked_once:
                self._blocked_once = True
                read_entered.set()
                assert release_read.wait(timeout=3.0), "health check should release blocked read"
            return self._raw.read(size)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._raw.close()

    def _blocking_open(path, mode="r", *args, **kwargs):
        f = real_open(path, mode, *args, **kwargs)
        if path == session.spool_path and "b" in mode:
            return _BlockingSpool(f)
        return f

    monkeypatch.setattr("builtins.open", _blocking_open)
    app = create_app(testing=True)

    async def _scenario() -> tuple[int, bytes, int]:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50001))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            stream_task = asyncio.create_task(client.get(f"/postlive/{session.token}.mkv"))
            # Wait asynchronously until the spool read is genuinely blocked.
            deadline = time.monotonic() + 2.0
            while not read_entered.is_set():
                assert time.monotonic() < deadline, "spool read never started"
                await asyncio.sleep(0.01)
            # If spool.read() ran on the event loop, this /health request would
            # stall until release_read's 3s timeout fails the assertion.
            health = await asyncio.wait_for(client.get("/health"), timeout=1.0)
            release_read.set()
            stream_resp = await asyncio.wait_for(stream_task, timeout=2.0)
            return stream_resp.status_code, stream_resp.content, health.status_code

    try:
        status, body, health_status = asyncio.run(_scenario())
        assert health_status == 200
        assert status == 200
        assert body == b"mkv-payload"
    finally:
        release_read.set()
        postlive_relay.close_all(reason="test teardown")


def test_ingest_media_play_offloads_progressive_fallback_toast_off_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(upload_store, "cleanup_uploads", lambda _s: {"removed": 0})
    monkeypatch.setattr(
        upload_store, "progressive_start_ready", lambda _meta, _sess: (False, "unsupported_format")
    )
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, *a, **k: {"url": item["url"], "title": item.get("title", "")},
    )

    toast_entered = threading.Event()
    release_toast = threading.Event()

    def _blocking_toast() -> None:
        toast_entered.set()
        assert release_toast.wait(timeout=3.0), "health check should release blocked toast"

    monkeypatch.setattr(upload_routes, "_progressive_fallback_toast", _blocking_toast)
    app = create_app(testing=True)

    async def _scenario() -> tuple[int, int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            upload_task = asyncio.create_task(
                client.post(
                    "/ingest/media/play",
                    data={"title": "Fallback Clip"},
                    files={"file": ("clip.mp4", b"video-bytes", "video/mp4")},
                )
            )
            deadline = time.monotonic() + 2.0
            while not toast_entered.is_set():
                assert time.monotonic() < deadline, "fallback toast never entered"
                await asyncio.sleep(0.01)
            # Event loop must stay responsive while fallback toast runs in threadpool.
            health = await asyncio.wait_for(client.get("/health"), timeout=1.0)
            release_toast.set()
            upload_resp = await asyncio.wait_for(upload_task, timeout=2.0)
            return upload_resp.status_code, health.status_code

    try:
        upload_status, health_status = asyncio.run(_scenario())
        assert health_status == 200
        assert upload_status == 200
    finally:
        release_toast.set()


# ---------------------------------------------------------------------------
# API-3: debug_log() level under RELAYTV_DEBUG=1 & redaction in debug/access logs
# ---------------------------------------------------------------------------


def test_debug_log_emits_with_info_log_level_and_scrubs_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELAYTV_LOG_LEVEL", "INFO")
    monkeypatch.setenv("RELAYTV_DEBUG", "1")
    monkeypatch.setattr(debug, "_LOGGING_CONFIGURED", False)
    debug_parent = logging.getLogger("relaytv.debug")
    prev_level = debug_parent.level
    debug_parent.setLevel(logging.NOTSET)

    records: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = _ListHandler()
    debug_parent.addHandler(handler)
    try:
        debug.configure_logging()
        debug.debug_log(
            "player",
            (
                "fetch https://alice:supersecret@media.lan:8096/v"
                "?api_key=jfkey123&X-Amz-Signature=amzsig&X-Goog-Signature=gsig&ok=1 "
                "Authorization: Bearer tok999 X-Plex-Token: plextok777 "
                "rel=/browse/stream/s1?path=%2Fa&sig=hmacsecret"
            ),
        )
    finally:
        debug_parent.removeHandler(handler)
        debug_parent.setLevel(prev_level)

    assert len(records) == 1
    msg = records[0]
    assert "https://media.lan:8096/v" in msg
    assert "ok=1" in msg
    for secret in ("supersecret", "alice", "jfkey123", "amzsig", "gsig", "tok999", "plextok777", "hmacsecret"):
        assert secret not in msg


def test_hot_access_filter_scrubs_sensitive_query_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELAYTV_ACCESS_LOG", "1")
    flt = debug._RelaytvHotAccessFilter()

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:1234",
            "GET",
            "/browse/stream/srv_1?path=%2Fvid&sig=secret_sig&exp=9999&X-Plex-Token=ptok",
            "1.1",
            200,
        ),
        exc_info=None,
    )
    assert flt.filter(record) is True
    rendered = record.getMessage()
    assert "secret_sig" not in rendered
    assert "ptok" not in rendered
    assert "path=%2Fvid" in rendered

    hot_record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:1234", "GET", "/status?foo=bar", "1.1", 200),
        exc_info=None,
    )
    assert flt.filter(hot_record) is False


# ---------------------------------------------------------------------------
# API-4: Non-finite float rejection & bounded /play_at timer registry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "raw_body"),
    [
        ("/volume", b'{"set": NaN}'),
        ("/volume", b'{"delta": Infinity}'),
        ("/seek", b'{"sec": NaN}'),
        ("/seek_abs", b'{"sec": Infinity}'),
        ("/overlay", b'{"text": "hello", "duration": NaN}'),
        ("/play_at", b'{"url": "https://example.com/v.mp4", "start_at": Infinity}'),
        ("/play_now", b'{"url": "https://example.com/v.mp4", "resume_pos": NaN}'),
        ("/play_temporary", b'{"url": "https://example.com/v.mp4", "timeout_sec": Infinity}'),
        ("/play_temporary", b'{"url": "https://example.com/v.mp4", "volume_override": NaN}'),
        ("/settings", b'{"volume": NaN}'),
        ("/browse/action", b'{"item_id": "x", "resume_pos": NaN}'),
        ("/queue/import", b'{"items": [{"url": "https://example.com/v.mp4", "duration": Infinity}]}'),
    ],
)
def test_non_finite_floats_rejected_with_422(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    raw_body: bytes,
) -> None:
    mpv_calls: list[object] = []
    monkeypatch.setattr(player, "mpv_set_result", lambda *a, **k: mpv_calls.append(a))

    client = TestClient(create_app(testing=True))
    resp = client.post(path, content=raw_body, headers={"Content-Type": "application/json"})

    assert resp.status_code == 422, (path, raw_body, resp.status_code, resp.text)
    assert mpv_calls == []


def test_play_at_caps_delay_and_bounds_pending_timers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled: list[bool] = []

    class _FakeTimer:
        def __init__(self, interval, fn):
            self.interval = interval
            self.fn = fn
            self.daemon = False

        def start(self):
            pass

        def cancel(self):
            cancelled.append(True)

    playback_routes.cancel_scheduled_play_at_timers()
    monkeypatch.setattr(routes.threading, "Timer", _FakeTimer)
    monkeypatch.setattr(playback_routes, "_PLAY_AT_MAX_PENDING", 3)

    client = TestClient(create_app(testing=True))
    try:
        too_far = client.post(
            "/play_at",
            json={"url": "https://example.com/v.mp4", "start_at": time.time() + 90000.0},
        )
        assert too_far.status_code == 400

        for idx in range(3):
            ok = client.post(
                "/play_at",
                json={"url": f"https://example.com/v{idx}.mp4", "start_at": time.time() + 300.0},
            )
            assert ok.status_code == 200

        overflow = client.post(
            "/play_at",
            json={"url": "https://example.com/v_extra.mp4", "start_at": time.time() + 300.0},
        )
        assert overflow.status_code == 429

        assert playback_routes.cancel_scheduled_play_at_timers() == 3
        assert len(cancelled) == 3

        after_cancel = client.post(
            "/play_at",
            json={"url": "https://example.com/v_new.mp4", "start_at": time.time() + 300.0},
        )
        assert after_cancel.status_code == 200
    finally:
        playback_routes.cancel_scheduled_play_at_timers()


# ---------------------------------------------------------------------------
# API-5: Unauthenticated GET DoS vectors (/idle/weather, /qr/connect.svg, i18n)
# ---------------------------------------------------------------------------


def test_idle_weather_ttl_cache_single_flight_and_bounded_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"idle_panels": {"weather": {"enabled": True}}, "weather": {"latitude": 40.0, "longitude": -74.0}},
    )
    idle_routes._WEATHER_CACHE.clear()

    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []
    read_limits: list[int] = []

    class _FakeResp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self, n: int = -1) -> bytes:
            read_limits.append(n)
            return self._body[:n] if n >= 0 else self._body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _single_flight_urlopen(req, timeout=10):
        calls.append(1)
        entered.set()
        assert release.wait(timeout=3.0)
        return _FakeResp(b'{"current": {"temperature_2m": 72}}')

    monkeypatch.setattr(idle_routes.urllib.request, "urlopen", _single_flight_urlopen)
    client = TestClient(create_app(testing=True))

    results: list[tuple[int, dict]] = []

    def _fetch() -> None:
        r = client.get("/idle/weather")
        results.append((r.status_code, r.json()))

    threads = [threading.Thread(target=_fetch) for _ in range(3)]
    for t in threads:
        t.start()
    assert entered.wait(timeout=2.0)
    time.sleep(0.05)
    release.set()
    for t in threads:
        t.join(timeout=3.0)

    assert len(results) == 3
    assert all(code == 200 and body == {"current": {"temperature_2m": 72}} for code, body in results)
    assert len(calls) == 1
    assert read_limits == [idle_routes._WEATHER_MAX_RESPONSE_BYTES + 1]

    # Subsequent request within TTL hits cache without calling urlopen again.
    cached = client.get("/idle/weather")
    assert cached.status_code == 200
    assert len(calls) == 1

    # Oversized response (> 256 KiB) must be rejected with 502.
    idle_routes._WEATHER_CACHE.clear()
    monkeypatch.setattr(
        idle_routes.urllib.request,
        "urlopen",
        lambda req, timeout=10: _FakeResp(b"{" + b" " * (idle_routes._WEATHER_MAX_RESPONSE_BYTES + 10) + b"}"),
    )
    oversized = client.get("/idle/weather")
    assert oversized.status_code == 502


def test_qr_connect_svg_validates_length_scheme_and_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = TestClient(create_app(testing=True))

    too_long = client.get("/qr/connect.svg", params={"u": "https://relaytv.lan/" + "a" * 600})
    assert too_long.status_code == 400

    bad_scheme = client.get("/qr/connect.svg", params={"u": "javascript:alert(1)"})
    assert bad_scheme.status_code == 400

    file_scheme = client.get("/qr/connect.svg", params={"u": "file:///etc/passwd"})
    assert file_scheme.status_code == 400

    class DataOverflowError(Exception):
        pass

    monkeypatch.setattr(
        routes,
        "_render_connect_qr_svg",
        lambda *_a, **_k: (_ for _ in ()).throw(DataOverflowError("too big")),
    )
    overflow = client.get("/qr/connect.svg", params={"u": "https://relaytv.lan:8787"})
    assert overflow.status_code == 400


def test_negotiate_accept_language_caps_length_tags_and_precomputes_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    supported = ["en", "fr", "es", "de"]

    # Tag beyond 32-tag cap is ignored.
    many_unknown = ",".join(f"xx-{i}" for i in range(40)) + ",fr"
    assert i18n.negotiate_accept_language(many_unknown, supported) == "en"

    # Header past 2 KiB cap is truncated before parsing.
    huge_header = ("x" * 2100) + ",fr"
    assert i18n.negotiate_accept_language(huge_header, supported) == "en"

    # Supported index is built once per call, not once per tag.
    build_calls = 0
    real_build = i18n._build_supported_locale_index

    def _spy_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return real_build(*args, **kwargs)

    monkeypatch.setattr(i18n, "_build_supported_locale_index", _spy_build)
    header = ",".join(f"zz-{i};q=0.5" for i in range(20)) + ",fr;q=0.4"
    assert i18n.negotiate_accept_language(header, supported) == "fr"
    assert build_calls == 1


# ---------------------------------------------------------------------------
# API-6: WebSocket send timeout, disconnect errors & subscriber cap
# ---------------------------------------------------------------------------


class _FakeWebSocket:
    def __init__(self, *, send_behavior):
        self.headers = {"sec-websocket-protocol": SUBPROTOCOL, "origin": "http://testserver", "host": "testserver"}
        self.scope = {"scheme": "ws"}
        self._send_behavior = send_behavior
        self.closed_codes: list[int] = []
        self.accepted = False

    async def accept(self, subprotocol=None):
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed_codes.append(code)

    async def send_json(self, payload: dict):
        return await self._send_behavior(payload)

    async def receive(self):
        await asyncio.Event().wait()


def test_websocket_send_timeout_and_disconnect_errors_retire_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(realtime_routes, "_WS_SEND_TIMEOUT_SEC", 0.05)

    async def _hang(_payload):
        await asyncio.Event().wait()

    async def _raise_runtime(_payload):
        raise RuntimeError("socket closed")

    async def _raise_oserror(_payload):
        raise OSError("broken pipe")

    async def _scenario() -> None:
        for session_fn, channel in (
            (realtime_routes._ui_websocket_session, UI_CHANNEL),
            (realtime_routes._x11_overlay_websocket_session, OVERLAY_CHANNEL),
        ):
            ws_hang = _FakeWebSocket(send_behavior=_hang)
            await asyncio.wait_for(session_fn(ws_hang), timeout=1.0)
            assert realtime_hub.subscriber_count(channel) == 0

        for behavior in (_raise_runtime, _raise_oserror):
            ws_err = _FakeWebSocket(send_behavior=behavior)
            await asyncio.wait_for(realtime_routes._ui_websocket_session(ws_err), timeout=1.0)
            assert realtime_hub.subscriber_count(UI_CHANNEL) == 0

    asyncio.run(_scenario())


def test_realtime_enforces_per_channel_subscriber_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(realtime_routes, "_MAX_CHANNEL_SUBSCRIBERS", 2)

    async def _noop_send(_payload):
        return None

    async def _scenario() -> None:
        for session_fn, sse_fn, channel in (
            (realtime_routes._ui_websocket_session, realtime_routes._ui_events_sse, UI_CHANNEL),
            (realtime_routes._x11_overlay_websocket_session, realtime_routes._x11_overlay_sse, OVERLAY_CHANNEL),
        ):
            subs = [
                realtime_hub.subscribe(channel, transport="websocket", maxsize=10)
                for _ in range(2)
            ]
            try:
                ws = _FakeWebSocket(send_behavior=_noop_send)
                await session_fn(ws)
                assert ws.accepted is False
                assert ws.closed_codes == [1013]

                sse_resp = await sse_fn(None)  # type: ignore[arg-type]
                assert sse_resp.status_code == 503
            finally:
                for sub in subs:
                    sub.close()

    asyncio.run(_scenario())


# ---------------------------------------------------------------------------
# API-7 & API-8: Plex/Browse stream close BackgroundTask & upload redaction
# ---------------------------------------------------------------------------


def test_plex_and_browse_streams_close_via_background_task_and_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TrackedResp:
        def __init__(self):
            self.closed = False

        def read(self, _size):
            return b""

        def close(self):
            self.closed = True

    class _FakeApp:
        class state:
            testing = True

    class _FakeReq:
        app = _FakeApp()
        client = type("_C", (), {"host": "127.0.0.1"})()
        headers = {}

    plex_raw = _TrackedResp()
    monkeypatch.setattr(
        plex_service.catalog_service,
        "media_stream",
        lambda *_a, **_k: PlexStreamResponse(status_code=200, headers={}, _response=plex_raw),
    )
    plex_resp = plex_routes.plex_stream("s1", _FakeReq())  # type: ignore[arg-type]
    assert plex_resp.background is not None
    assert plex_raw.closed is False
    asyncio.run(plex_resp.background())
    assert plex_raw.closed is True

    browse_raw = _TrackedResp()
    monkeypatch.setattr(
        browse_service,
        "open_custom_plex_stream",
        lambda *_a, **_k: PlexStreamResponse(status_code=200, headers={}, _response=browse_raw),
    )
    browse_resp = browse_routes.browse_stream("srv1", _FakeReq(), path="/a")  # type: ignore[arg-type]
    assert browse_resp.background is not None
    assert browse_raw.closed is False
    asyncio.run(browse_resp.background())
    assert browse_raw.closed is True

    # Construction error also closes the upstream stream immediately.
    plex_err_raw = _TrackedResp()
    monkeypatch.setattr(
        plex_service.catalog_service,
        "media_stream",
        lambda *_a, **_k: PlexStreamResponse(status_code=200, headers={}, _response=plex_err_raw),
    )
    monkeypatch.setattr(
        plex_routes,
        "StreamingResponse",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(RuntimeError):
        plex_routes.plex_stream("s1", _FakeReq())  # type: ignore[arg-type]
    assert plex_err_raw.closed is True


def test_ingest_media_play_redacts_now_playing_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setenv("RELAYTV_UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(uploads_dir), raising=False)
    monkeypatch.setattr(upload_store, "cleanup_uploads", lambda _s: {"removed": 0})
    monkeypatch.setattr(
        upload_store, "progressive_start_ready", lambda _meta, _sess: (False, "buffering")
    )
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, *a, **k: {
            "url": item["url"],
            "title": "My Clip",
            "_local_stream_path": "/data/uploads/internal/secret_clip.mp4",
            "stream": "http://127.0.0.1:8787/youtube-stream/cap_secret",
            "headers": {"Authorization": "Bearer secret_header"},
        },
    )

    client = TestClient(create_app(testing=True))
    resp = client.post(
        "/ingest/media/play",
        data={"title": "My Clip"},
        files={"file": ("clip.mp4", b"video-bytes", "video/mp4")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "_local_stream_path" not in body["now_playing"]
    assert "stream" not in body["now_playing"]
    assert "headers" not in body["now_playing"]
    assert "secret_clip" not in json.dumps(body)
    assert "cap_secret" not in json.dumps(body)
    assert "secret_header" not in json.dumps(body)


# ---------------------------------------------------------------------------
# API-9: queue_dedupe locked snapshot, overlay single Qt fallback, JF origin clear
# ---------------------------------------------------------------------------


def test_queue_dedupe_uses_locked_snapshot_with_queue_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        state,
        "QUEUE",
        [
            {"url": "https://example.com/a.mp4", "title": "A"},
            {"url": "https://example.com/a.mp4", "title": "A dup"},
            {"url": "https://example.com/b.mp4", "title": "B"},
        ],
        raising=False,
    )
    pushed: list[dict] = []
    monkeypatch.setattr(
        routes,
        "_ui_event_push_queue",
        lambda action, **kw: pushed.append({"action": action, **kw}),
    )
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda force=True: False)

    # Simulate a concurrent mutation arriving right after QUEUE_LOCK is released.
    def _mutate_during_persist(_payload):
        with state.QUEUE_LOCK:
            state.QUEUE.append({"url": "https://example.com/concurrent.mp4", "title": "Concurrent"})

    monkeypatch.setattr(state, "persist_queue_payload", _mutate_during_persist)

    client = TestClient(create_app(testing=True))
    resp = client.post("/queue/dedupe")
    assert resp.status_code == 200
    body = resp.json()
    assert body["changed"] is True
    assert body["removed_count"] == 1
    assert body["queue_length"] == 2
    assert [it["url"] for it in body["queue"]] == [
        "https://example.com/a.mp4",
        "https://example.com/b.mp4",
    ]
    assert all(len(str(it.get("queue_id") or "")) == 32 for it in body["queue"])
    assert pushed and pushed[0]["queue_length"] == 2


def test_overlay_native_qt_fallback_invokes_qt_toast_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    qt_calls: list[dict] = []
    overlay_pushes: list[dict] = []

    monkeypatch.setattr(routes, "_ensure_notification_surface", lambda **_k: None)
    monkeypatch.setattr(routes, "_notification_capabilities", lambda: {"notification_strategy": "qt_shell"})
    monkeypatch.setattr(routes, "_overlay_prefers_native_qt_toast", lambda _img=None: True)
    monkeypatch.setattr(routes, "_x11_overlay_push", lambda payload: overlay_pushes.append(dict(payload)))

    def _failing_qt_toast(**kwargs):
        qt_calls.append(dict(kwargs))
        return {"error": "ipc_unavailable"}

    monkeypatch.setattr(player, "qt_shell_runtime_overlay_toast", _failing_qt_toast)

    client = TestClient(create_app(testing=True))
    resp = client.post("/overlay", json={"text": "Hello TV"})
    assert resp.status_code == 200
    assert resp.json()["delivery_mode"] == "overlay_fallback"
    assert len(qt_calls) == 1
    assert len(overlay_pushes) == 1

    # Also verify exception path does not retry qt_shell_runtime_overlay_toast.
    qt_calls.clear()
    overlay_pushes.clear()

    def _raising_qt_toast(**kwargs):
        qt_calls.append(dict(kwargs))
        raise RuntimeError("socket broken")

    monkeypatch.setattr(player, "qt_shell_runtime_overlay_toast", _raising_qt_toast)
    resp2 = client.post("/overlay", json={"text": "Hello TV 2"})
    assert resp2.status_code == 200
    assert resp2.json()["delivery_mode"] == "overlay_fallback"
    assert len(qt_calls) == 1
    assert len(overlay_pushes) == 1


def test_settings_repointing_jellyfin_origin_clears_username_and_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = {
        "jellyfin_server_url": "http://jf-old.lan:8096",
        "jellyfin_api_key": "old-key",
        "jellyfin_password": "old-password",
        "jellyfin_username": "old-user",
        "jellyfin_user_id": "old-uid-123",
    }
    monkeypatch.setattr(state, "get_settings", lambda: dict(stored))
    monkeypatch.setattr(state, "update_settings", lambda patch: stored.update(patch) or dict(stored))
    monkeypatch.setattr("relaytv_app.routes.settings.sync_runtime_config_from_settings", lambda _s, **_k: None)
    monkeypatch.setattr("relaytv_app.routes.settings.jellyfin_receiver.stop", lambda: None)
    monkeypatch.setattr("relaytv_app.routes.settings.jellyfin_receiver.start", lambda: None)
    monkeypatch.setattr("relaytv_app.routes.settings.jellyfin_receiver.request_reconnect", lambda **_k: None, raising=False)
    monkeypatch.setattr(
        "relaytv_app.routes.settings._overlay_sync_idle_visual_surfaces_after_settings",
        lambda: None,
    )
    monkeypatch.setattr(
        "relaytv_app.url_boundary.has_forbidden_resolved_address", lambda _h: False
    )

    client = TestClient(create_app(testing=True))
    resp = client.post("/settings", json={"jellyfin_server_url": "http://jf-new.lan:8096"})
    assert resp.status_code == 200
    assert stored["jellyfin_api_key"] == ""
    assert stored["jellyfin_password"] == ""
    assert stored["jellyfin_username"] == ""
    assert stored["jellyfin_user_id"] == ""

    # Supplying a new username while changing origin keeps it while clearing stale user_id.
    stored.update({"jellyfin_username": "alice", "jellyfin_user_id": "uid-old"})
    resp2 = client.post(
        "/settings",
        json={"jellyfin_server_url": "http://jf-third.lan:8096", "jellyfin_username": "bob"},
    )
    assert resp2.status_code == 200
    assert stored["jellyfin_username"] == "bob"
    assert stored["jellyfin_user_id"] == ""


# ---------------------------------------------------------------------------
# SEC-8 & SEC-10: public_media redaction, api_auth scheme check, loopback gates
# ---------------------------------------------------------------------------


def test_public_media_redacts_youtube_stream_query_keys_and_nested_items() -> None:
    assert public_media.sanitize_public_url("/youtube-stream/cap-tok-1") == ""
    assert public_media.sanitize_public_url("http://127.0.0.1:8787/youtube-stream/cap-tok-1") == ""

    url = (
        "https://cdn.example/video.mp4"
        "?ok=keep"
        "&x-mediabrowser-token=mb"
        "&expire=1234"
        "&x-expires=5678"
        "&x-signature=xsig"
        "&refresh_token=rtok"
        "&id_token=idtok"
        "&session_id=sid"
        "&X-Goog-Signature=gsig"
        "&X-Goog-Credential=gcred"
    )
    assert public_media.sanitize_public_url(url) == "https://cdn.example/video.mp4?ok=keep"

    original = {
        "title": "Movie",
        "url": "https://cdn.example/movie?ok=1&x-mediabrowser-token=topsecret",
        "meta": {
            "_private": "drop-me",
            "token": "drop-token",
            "poster": "https://u:p@cdn.example/poster.jpg?X-Goog-Signature=gsig&w=400",
            "notes": "watch https://u:p@cdn.example/clip?refresh_token=rtok",
            "urls": [
                "/youtube-stream/cap-tok-2",
                "https://cdn.example/a?session_id=sid&keep=2",
                {"headers": {"Authorization": "Bearer secret"}, "label": "track1"},
            ],
        },
    }
    cleaned = public_media.public_media_item(original)
    serialized = json.dumps(cleaned)
    for secret in ("topsecret", "drop-me", "drop-token", "gsig", "rtok", "cap-tok-2", "sid", "Bearer"):
        assert secret not in serialized
    assert cleaned["meta"]["poster"] == "https://cdn.example/poster.jpg?w=400"
    assert cleaned["meta"]["urls"] == [
        "https://cdn.example/a?keep=2",
        {"label": "track1"},
    ]
    # Original nested object must remain unmutated.
    assert original["meta"]["token"] == "drop-token"


def test_api_auth_is_cross_site_compares_scheme_when_host_omits_port() -> None:
    assert (
        api_auth._is_cross_site(
            origin="https://tv.example.com",
            host="tv.example.com",
            scheme="http",
        )
        is True
    )
    assert (
        api_auth._is_cross_site(
            origin="http://tv.example.com",
            host="tv.example.com",
            scheme="https",
        )
        is True
    )
    assert (
        api_auth._is_cross_site(
            referer="https://tv.example.com/ui",
            host="tv.example.com",
            scheme="http",
        )
        is True
    )
    assert (
        api_auth._is_cross_site(
            origin="https://tv.example.com",
            host="tv.example.com",
            scheme="https",
        )
        is False
    )
    assert (
        api_auth._is_cross_site(
            origin="http://tv.example.com",
            host="tv.example.com",
            scheme="http",
        )
        is False
    )
    assert (
        api_auth.cross_site_write_request(
            "POST",
            "/clear",
            origin="https://tv.example.com",
            host="tv.example.com",
            scheme="http",
        )
        is True
    )


def test_x11_overlay_page_embeds_token_only_for_loopback_requests() -> None:
    token = api_auth.overlay_client_token()
    assert token

    # Zero-arg direct invocation (used by JS syntax gate) must work and omit token.
    direct_html = routes.x11_overlay_page().body.decode("utf-8")
    assert "__OVERLAY_CLIENT_TOKEN__" not in direct_html
    assert token not in direct_html

    app = create_app(testing=True)
    # Loopback client gets the token.
    local_html = TestClient(app, client=("127.0.0.1", 51000)).get("/x11/overlay").text
    assert token in local_html

    # LAN client never receives the overlay client token.
    lan_html = TestClient(app, client=("192.168.1.55", 51000)).get("/x11/overlay").text
    assert "__OVERLAY_CLIENT_TOKEN__" not in lan_html
    assert token not in lan_html

    # Non-testing app does not treat Starlette's "testclient" host as loopback.
    app.state.testing = False
    non_test_html = TestClient(app).get("/x11/overlay").text
    assert token not in non_test_html


def test_plex_and_browse_streams_reject_testclient_outside_testing_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(testing=True)
    app.state.testing = False

    client = TestClient(app)
    r_plex = client.get("/plex/stream/tok-1")
    r_browse = client.get("/browse/stream/srv_1?path=/a&exp=1&sig=x")
    assert r_plex.status_code == 403
    assert r_browse.status_code == 403


def test_model_rejects_nonfinite_with_validation_error():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        playback_routes.SeekAbsReq(sec=float("nan"))


def test_nonfinite_http_errors_use_field_locations():
    client = TestClient(create_app(testing=True))
    for raw in (b'{"set":NaN}', b'{"set":"1e309"}'):
        response = client.post("/volume", content=raw, headers={"Content-Type": "application/json"})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "set"]


def test_app_shutdown_cancels_scheduled_play_at_timers(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from relaytv_app import main

    monkeypatch.setattr(main, "THUMB_DIR", str(tmp_path / "thumbs"))
    monkeypatch.setattr(main, "load_state_from_disk", lambda: None)
    monkeypatch.setattr(main.postlive_relay, "sweep_spool_root", lambda: None)
    monkeypatch.setattr(main.upload_store, "cleanup_uploads", lambda *_: None)
    monkeypatch.setattr(main, "stop_mpv", lambda **_: None)
    monkeypatch.setattr(main, "stop_x11_overlay", lambda: None)
    monkeypatch.setattr(main, "stop_splash_screen", lambda: None)
    monkeypatch.setattr(main, "stop_cec_monitor", lambda: None)

    playback_routes.cancel_scheduled_play_at_timers()
    try:
        with TestClient(main.create_app(testing=True)) as client:
            resp = client.post(
                "/play_at",
                json={"url": "https://example.com/clip.mp4", "start_at": time.time() + 3600},
            )
            assert resp.status_code == 200, resp.text
            assert len(playback_routes._PLAY_AT_TIMERS) == 1
            timer = next(iter(playback_routes._PLAY_AT_TIMERS.values()))
        assert playback_routes._PLAY_AT_TIMERS == {}
        assert timer.finished.is_set()
    finally:
        playback_routes.cancel_scheduled_play_at_timers()
