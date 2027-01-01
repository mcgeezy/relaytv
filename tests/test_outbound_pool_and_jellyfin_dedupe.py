# SPDX-License-Identifier: GPL-3.0-only
"""Revert-proof tests for outbound keep-alive pooling, double-DNS removal,
_SERIES_GROUPS bounding, and Jellyfin outbound report serialization / track dedupe.
"""

from __future__ import annotations

from contextlib import contextmanager
import http.client
import http.server
import json
import socket
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from relaytv_app import player, routes, state, url_boundary
from relaytv_app.integrations import browse_service, jellyfin_receiver, jellyfin_service
from relaytv_app.integrations.plex_client import PlexClient
from relaytv_app.integrations.seerr_client import SeerrClient, SeerrConfig
from relaytv_app.main import create_app


class _KeepAliveTestServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        self.client_ports: list[int] = []
        self.request_paths: list[str] = []
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _KeepAliveHandler)


class _KeepAliveHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _consume_body(self) -> None:
        raw_len = self.headers.get("Content-Length")
        if raw_len:
            try:
                remaining = int(raw_len)
                if remaining > 0:
                    self.rfile.read(remaining)
            except Exception:
                pass

    def _send_json(self, status: int, payload: object, *, close: bool = False) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self) -> None:  # noqa: N802
        self._consume_body()
        with self.server.lock:
            self.server.client_ports.append(int(self.client_address[1]))
            self.server.request_paths.append(self.path)

        if self.path == "/api/v1/status":
            self._send_json(200, {"version": "3.4.1"})
            return
        if self.path == "/identity":
            self._send_json(200, {"MediaContainer": {"machineIdentifier": "plex-1"}})
            return
        if self.path == "/System/Info/Public":
            self._send_json(200, {"ServerName": "Custom JF", "Id": "jf-1"})
            return
        if self.path == "/drop-after":
            # Advertise keep-alive on the wire, then abruptly drop the server socket.
            self._send_json(200, {"dropped": True})
            self.close_connection = True
            return
        if self.path == "/chunked":
            chunks = [b'{"chunked":', b"true}"]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return
        if self.path == "/large":
            self._send_json(200, {"padding": "x" * 1024})
            return
        if self.path == "/error":
            self._send_json(500, {"error": "boom"})
            return
        self._send_json(200, {"ok": True, "path": self.path})

    def log_message(self, *_args) -> None:
        return


@contextmanager
def _running_keepalive_server():
    server = _KeepAliveTestServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@pytest.fixture(autouse=True)
def _clean_outbound_and_jellyfin_state():
    clear_pool = getattr(url_boundary, "clear_connection_pool", None)
    if callable(clear_pool):
        clear_pool()
    browse_service._clear_dedupe_caches()
    jellyfin_service.reset_command_state()
    yield
    if callable(clear_pool):
        clear_pool()
    browse_service._clear_dedupe_caches()
    jellyfin_service.reset_command_state()


def test_outbound_keepalive_reuses_single_tcp_connection_and_single_dns_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dns_lookups: list[tuple[str, object]] = []
    orig_getaddrinfo = socket.getaddrinfo

    def _counting_getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, str) and host.endswith(".pooltest.lan"):
            dns_lookups.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 80))]
        return orig_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(url_boundary.socket, "getaddrinfo", _counting_getaddrinfo)

    with _running_keepalive_server() as server:
        port = server.server_port

        # 1. url_boundary.safe_urlopen reuses 1 TCP socket and performs 1 getaddrinfo total.
        dns_lookups.clear()
        with url_boundary.safe_urlopen(f"http://direct.pooltest.lan:{port}/ping", timeout=2.0) as r1:
            assert json.loads(r1.read().decode("utf-8"))["ok"] is True
        with url_boundary.safe_urlopen(f"http://direct.pooltest.lan:{port}/ping2", timeout=2.0) as r2:
            assert json.loads(r2.read().decode("utf-8"))["ok"] is True
        with url_boundary.safe_urlopen(f"http://direct.pooltest.lan:{port}/chunked", timeout=2.0) as r3:
            assert json.loads(r3.read().decode("utf-8")) == {"chunked": True}

        assert len(dns_lookups) == 1
        assert len(server.client_ports) == 3
        assert len(set(server.client_ports)) == 1

        # 2. SeerrClient reuses 1 TCP socket and performs 1 getaddrinfo total across requests.
        server.client_ports.clear()
        dns_lookups.clear()
        cfg = SeerrConfig(
            enabled=True,
            server_url=f"http://seerr.pooltest.lan:{port}",
            api_key="test-key",
            shared_requests_enabled=False,
            request_user_id=None,
        )
        seerr = SeerrClient(cfg)
        assert seerr.get("/status") == {"version": "3.4.1"}
        assert seerr.get("/status") == {"version": "3.4.1"}
        assert len(dns_lookups) == 1
        assert len(set(server.client_ports)) == 1

        # 3. PlexClient reuses 1 TCP socket and performs 1 getaddrinfo total across requests.
        server.client_ports.clear()
        dns_lookups.clear()
        plex = PlexClient(f"http://plex.pooltest.lan:{port}", token="plex-tok")
        assert len(dns_lookups) == 1  # normalize_server_url resolved once at init
        dns_lookups.clear()
        assert plex.get("/identity") == {"MediaContainer": {"machineIdentifier": "plex-1"}}
        assert plex.get("/identity") == {"MediaContainer": {"machineIdentifier": "plex-1"}}
        assert len(dns_lookups) == 1
        assert len(set(server.client_ports)) == 1

        # 4. browse_service._custom_jf_get_json reuses persistent opener, 1 socket, and 1 DNS lookup.
        server.client_ports.clear()
        dns_lookups.clear()
        jf1 = browse_service._custom_jf_get_json(
            f"http://customjf.pooltest.lan:{port}/System/Info/Public", token="jf-tok"
        )
        jf2 = browse_service._custom_jf_get_json(
            f"http://customjf.pooltest.lan:{port}/System/Info/Public", token="jf-tok"
        )
        assert jf1["ServerName"] == "Custom JF"
        assert jf2["ServerName"] == "Custom JF"
        assert len(dns_lookups) == 1
        assert len(set(server.client_ports)) == 1


def test_outbound_pool_recovers_from_stale_idle_disconnect_and_partial_or_error_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _running_keepalive_server() as server:
        port = server.server_port
        base = f"http://127.0.0.1:{port}"

        # 1. Server drops idle socket after /drop-after; stale check recovers transparently.
        with url_boundary.safe_urlopen(f"{base}/drop-after", timeout=2.0) as r1:
            assert json.loads(r1.read().decode("utf-8"))["dropped"] is True
        # Give server thread a brief moment to exit its loop and close the socket.
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            with url_boundary._CONNECTION_POOL._lock:
                buckets = list(url_boundary._CONNECTION_POOL._buckets.values())
                sock = buckets[0][-1][0].sock if buckets and buckets[0] else None
            if sock is not None and url_boundary._socket_is_stale(sock):
                break
            time.sleep(0.01)

        with url_boundary.safe_urlopen(f"{base}/ping", timeout=2.0) as r2:
            assert json.loads(r2.read().decode("utf-8"))["ok"] is True
        assert len(server.client_ports) == 2
        assert server.client_ports[0] != server.client_ports[1]

        # 2. Even if _socket_is_stale misses a race and RemoteDisconnected fires mid-request,
        # the handler transparently retries once on a fresh socket.
        server.client_ports.clear()
        with url_boundary.safe_urlopen(f"{base}/drop-after", timeout=2.0) as r3:
            assert json.loads(r3.read().decode("utf-8"))["dropped"] is True
        time.sleep(0.03)
        monkeypatch.setattr(url_boundary, "_socket_is_stale", lambda _sock: False)
        with url_boundary.safe_urlopen(f"{base}/ping", timeout=2.0) as r4:
            assert json.loads(r4.read().decode("utf-8"))["ok"] is True
        assert len(server.client_ports) == 2
        assert server.client_ports[0] != server.client_ports[1]
        monkeypatch.undo()

        # 3. Partially-read streaming response closes socket instead of returning it to pool.
        server.client_ports.clear()
        resp = url_boundary.safe_urlopen(f"{base}/large", timeout=2.0)
        partial = resp.read(16)
        assert len(partial) == 16
        resp.close()
        with url_boundary.safe_urlopen(f"{base}/ping", timeout=2.0) as r5:
            assert json.loads(r5.read().decode("utf-8"))["ok"] is True
        assert len(server.client_ports) == 2
        assert server.client_ports[0] != server.client_ports[1]

        # 4. Non-2xx/3xx error responses are not pooled either.
        server.client_ports.clear()
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            url_boundary.safe_urlopen(f"{base}/error", timeout=2.0)
        exc_info.value.close()
        with url_boundary.safe_urlopen(f"{base}/ping", timeout=2.0) as r6:
            assert json.loads(r6.read().decode("utf-8"))["ok"] is True
        assert len(server.client_ports) == 2
        assert server.client_ports[0] != server.client_ports[1]


def test_outbound_pool_isolates_allow_private_and_blocks_private_dns_rebind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dns_answers: list[str] = []
    connect_targets: list[tuple[str, int]] = []
    orig_connect = socket.socket.connect

    def _rebind_getaddrinfo(host, port, *args, **kwargs):
        if host == "isolated.pooltest.lan":
            ip = "127.0.0.1" if not dns_answers else "192.168.1.50"
            dns_answers.append(ip)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 80))]
        raise socket.gaierror("unexpected host")

    def _spy_connect(sock, address):
        connect_targets.append((address[0], int(address[1])))
        if address[0] == "192.168.1.50":
            raise AssertionError("allow_private=False must block before socket.connect")
        return orig_connect(sock, address)

    monkeypatch.setattr(url_boundary.socket, "getaddrinfo", _rebind_getaddrinfo)
    monkeypatch.setattr(url_boundary.socket.socket, "connect", _spy_connect)

    with _running_keepalive_server() as server:
        port = server.server_port
        # Warm pool with allow_private=True -> 127.0.0.1 socket cached under allow_private=True key.
        with url_boundary.safe_urlopen(
            f"http://isolated.pooltest.lan:{port}/ping", timeout=2.0, allow_private=True
        ) as resp:
            assert json.loads(resp.read().decode("utf-8"))["ok"] is True
        assert dns_answers == ["127.0.0.1"]

        # Subsequent allow_private=False request MUST NOT reuse the allow_private=True pooled socket
        # and MUST block the private/rebound 192.168.1.50 resolution before connect().
        with pytest.raises(urllib.error.URLError):
            url_boundary.safe_urlopen(
                f"http://isolated.pooltest.lan:{port}/ping", timeout=2.0, allow_private=False
            )
        assert dns_answers == ["127.0.0.1", "192.168.1.50"]
        assert ("192.168.1.50", port) not in connect_targets

        # Literal loopback/private/CGNAT must also be rejected immediately when allow_private=False.
        for private_url in (
            f"http://127.0.0.1:{port}/ping",
            "http://10.0.0.5/ping",
            "http://100.64.0.1/ping",
        ):
            with pytest.raises(urllib.error.URLError):
                url_boundary.safe_urlopen(private_url, timeout=2.0, allow_private=False)


def test_outbound_pool_enforces_idle_ttl_per_key_and_max_key_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    monkeypatch.setattr(url_boundary.time, "monotonic", lambda: now[0])
    pool = url_boundary._OutboundConnectionPool(
        idle_ttl_sec=30.0, max_idle_per_key=2, max_keys=3
    )

    def _make_conn(label: str):
        conn = MagicMock(spec=http.client.HTTPConnection)
        sock = MagicMock()
        sock._closed = False
        sock.fileno.return_value = 99
        sock.pending.return_value = 0
        conn.sock = sock
        conn.label = label
        return conn

    monkeypatch.setattr(url_boundary, "_socket_is_stale", lambda _sock: False)

    k1 = ("http", "a.example", 80, True, 0)
    c1, c2, c3 = _make_conn("1"), _make_conn("2"), _make_conn("3")
    pool.release(k1, c1, ssl_context=None)
    pool.release(k1, c2, ssl_context=None)
    pool.release(k1, c3, ssl_context=None)
    c1.close.assert_called_once()  # oldest evicted when exceeding max_idle_per_key=2

    # Exceeding max_keys=3 evicts LRU bucket and closes its connections.
    for idx in range(2, 5):
        pool.release(("http", f"h{idx}.example", 80, True, 0), _make_conn(f"h{idx}"), ssl_context=None)
    c2.close.assert_called_once()
    c3.close.assert_called_once()

    # Expired TTL entry is closed and skipped on acquire.
    k_ttl = ("http", "ttl.example", 80, True, 0)
    c_ttl = _make_conn("ttl")
    pool.release(k_ttl, c_ttl, ssl_context=None)
    now[0] = 131.0
    assert pool.acquire(k_ttl, timeout=2.0, ssl_context=None) is None
    c_ttl.close.assert_called_once()


def test_browse_series_groups_evicts_oldest_above_max_bound() -> None:
    cap = getattr(browse_service, "MAX_SERIES_GROUPS", browse_service.MAX_DEDUPED_ITEMS)
    total = cap + 25
    items: list[dict[str, object]] = []
    for idx in range(total):
        sid = f"series-{idx:04d}"
        items.append(
            {
                "item_id": f"jf:{sid}",
                "raw_item_id": sid,
                "source_id": "jf_primary",
                "source_type": "jellyfin",
                "source_name": "JF",
                "source_latency_ms": 10.0,
                "type": "series",
                "title": f"Show {idx:04d}",
                "year": "2024",
            }
        )
        items.append(
            {
                "item_id": f"plex:{sid}",
                "raw_item_id": f"/library/metadata/{idx}",
                "source_id": "plex_primary",
                "source_type": "plex",
                "source_name": "Plex",
                "source_latency_ms": 20.0,
                "type": "series",
                "title": f"Show {idx:04d}",
                "year": "2024",
            }
        )

    browse_service.deduplicate_items(items)
    assert len(browse_service._SERIES_GROUPS) == cap
    for evicted_idx in range(25):
        assert f"jf:series-{evicted_idx:04d}" not in browse_service._SERIES_GROUPS
    for retained_idx in range(25, total):
        assert f"jf:series-{retained_idx:04d}" in browse_service._SERIES_GROUPS


def test_jellyfin_emit_progress_hint_blocked_before_send_is_dropped_by_emit_stopped_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real thread-barrier race: slow in-flight progress hint must never land after stop."""
    jellyfin_service.reset_command_state()
    now_item = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-race-1",
        "jellyfin_play_session_id": "ps-race-1",
        "url": "http://jf.local/Videos/item-race-1/stream?PlaySessionId=ps-race-1",
        "duration_sec": 600.0,
        "resume_pos": 120.0,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now_item), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", "http://jf.local")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "running", True)
    monkeypatch.setattr(
        jellyfin_receiver,
        "_request_context",
        lambda: SimpleNamespace(
            enabled=True,
            running=True,
            server_url="http://jf.local",
            control_token="tok",
            generation=1,
        ),
    )

    entered_barrier = threading.Event()
    release_barrier = threading.Event()
    stopped_done = threading.Event()
    wire_events: list[tuple[str, object]] = []
    wire_lock = threading.Lock()
    spawned_threads: list[threading.Thread] = []

    orig_thread = jellyfin_service.threading.Thread

    def _capture_thread(*args, **kwargs):
        t = orig_thread(*args, **kwargs)
        spawned_threads.append(t)
        return t

    monkeypatch.setattr(jellyfin_service.threading, "Thread", _capture_thread)

    def _blocking_mpv_get_many(_props):
        entered_barrier.set()
        assert release_barrier.wait(timeout=2.0), "progress barrier was never released"
        return {"pause": False, "time-pos": 120.0, "duration": 600.0}

    monkeypatch.setattr(player, "mpv_get_many", _blocking_mpv_get_many)
    monkeypatch.setattr(
        jellyfin_receiver, "_stopped_duplicate_suppressed", lambda *_a, **_kw: False
    )

    def _fake_post_json(_context, path: str, payload: dict, **_kw):
        with wire_lock:
            wire_events.append((path, dict(payload)))
        if path == "/Sessions/Playing/Stopped":
            stopped_done.set()
        return f"http://jf.local{path}"

    monkeypatch.setattr(jellyfin_receiver, "_post_json_for", _fake_post_json)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_stopped", lambda *_a, **_kw: None)

    jellyfin_service.emit_progress_hint()
    try:
        assert entered_barrier.wait(timeout=2.0), "emit_progress_hint never entered mpv_get_many"

        # Competing stop arrives while progress hint is still blocked before HTTP send.
        stopped_payload = jellyfin_service.stopped_snapshot_from_now(now_item, 180.0, 600.0)
        jellyfin_service.emit_stopped_payload(stopped_payload, now=now_item)
    finally:
        release_barrier.set()
    assert stopped_done.wait(timeout=2.0), "emit_stopped_payload did not complete"
    for thread in spawned_threads:
        thread.join(timeout=2.0)
        assert not thread.is_alive()

    # The stale emit_progress_hint (PositionTicks=120s) must be dropped;
    # only the stopped sequence (final progress 180s -> stopped 180s) may land.
    assert [path for path, _ in wire_events] == [
        "/Sessions/Playing/Progress",
        "/Sessions/Playing/Stopped",
    ]
    assert wire_events[0][1]["PositionTicks"] == 180 * 10_000_000
    assert wire_events[1][1]["PositionTicks"] == 180 * 10_000_000

    # A subsequent stale emit_progress_hint after stop is also dropped immediately.
    wire_events.clear()
    jellyfin_service.emit_progress_hint()
    assert wire_events == []


def test_jellyfin_outbound_report_serializes_start_progress_and_stopped_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jellyfin_service.reset_command_state()
    now_item = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-order-1",
        "jellyfin_play_session_id": "ps-order-1",
        "url": "http://jf.local/Videos/item-order-1/stream?PlaySessionId=ps-order-1",
        "duration_sec": 300.0,
        "resume_pos": 10.0,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now_item), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda _props: {"pause": False, "time-pos": 25.0, "duration": 300.0},
    )
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", "http://jf.local")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "running", True)
    monkeypatch.setattr(
        jellyfin_receiver,
        "_request_context",
        lambda: SimpleNamespace(
            enabled=True,
            running=True,
            server_url="http://jf.local",
            control_token="tok",
            generation=1,
        ),
    )
    monkeypatch.setattr(
        jellyfin_receiver, "_stopped_duplicate_suppressed", lambda *_a, **_kw: False
    )

    entered_start = threading.Event()
    release_start = threading.Event()
    stopped_done = threading.Event()
    wire_events: list[str] = []
    wire_lock = threading.Lock()
    spawned_threads: list[threading.Thread] = []
    orig_thread = jellyfin_service.threading.Thread

    def _capture_thread(*args, **kwargs):
        t = orig_thread(*args, **kwargs)
        spawned_threads.append(t)
        return t

    monkeypatch.setattr(jellyfin_service.threading, "Thread", _capture_thread)

    def _fake_post_json(_context, path: str, _payload: dict, **_kw):
        with wire_lock:
            wire_events.append(path)
        if path == "/Sessions/Playing":
            entered_start.set()
            assert release_start.wait(timeout=2.0)
        elif path == "/Sessions/Playing/Stopped":
            stopped_done.set()
        return f"http://jf.local{path}"

    monkeypatch.setattr(jellyfin_receiver, "_post_json_for", _fake_post_json)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_start", lambda *_a, **_kw: None)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_stopped", lambda *_a, **_kw: None)

    jellyfin_service.emit_playback_start_hint()
    try:
        assert entered_start.wait(timeout=2.0)

        # Queue a progress hint, then immediately stop while Start is still in flight.
        jellyfin_service.emit_progress_hint()
        stopped_payload = jellyfin_service.stopped_snapshot_from_now(now_item, 30.0, 300.0)
        jellyfin_service.emit_stopped_payload(stopped_payload, now=now_item)
    finally:
        release_start.set()
    assert stopped_done.wait(timeout=2.0)
    for thread in spawned_threads:
        thread.join(timeout=2.0)
        assert not thread.is_alive()

    # Superseded start-trailing progress and queued emit_progress_hint must both be skipped,
    # and Stopped must land strictly after Start.
    assert wire_events == [
        "/Sessions/Playing",
        "/Sessions/Playing/Progress",
        "/Sessions/Playing/Stopped",
    ]


def test_jellyfin_deduped_track_and_stream_options_preserve_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mpv_sets: list[tuple[str, object]] = []
    tracks = [
        {"id": 1, "type": "audio", "ff-index": 0, "lang": "eng", "title": "English", "selected": True},
        {"id": 2, "type": "audio", "ff-index": 1, "lang": "jpn", "title": "Japanese", "selected": False},
        {"id": 3, "type": "sub", "ff-index": 2, "lang": "eng", "title": "English", "selected": False},
    ]

    def _mpv_set(prop, val):
        mpv_sets.append((prop, val))
        if prop == "aid":
            for row in tracks:
                if row["type"] == "audio":
                    row["selected"] = row["id"] == val
        elif prop == "sid":
            for row in tracks:
                if row["type"] == "sub":
                    row["selected"] = row["id"] == val

    monkeypatch.setattr(player, "mpv_get", lambda prop: tracks if prop == "track-list" else None)
    monkeypatch.setattr(player, "mpv_set", _mpv_set)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda _props, **kw: {"track-list": tracks, "sid": 3, "sub-visibility": True},
    )

    assert jellyfin_service.try_set_mpv_audio_track(
        language="jpn", display="Japanese", preferred_stream_index=1
    ) is True
    assert ("aid", 2) in mpv_sets

    assert jellyfin_service.try_set_mpv_subtitle_track(
        language="eng", display="English", preferred_stream_index=2
    ) is True
    assert ("sid", 3) in mpv_sets
    assert ("sub-visibility", True) in mpv_sets

    a_idx, a_lang = jellyfin_service.runtime_selected_audio_stream(
        [{"index": 0, "language": "eng"}, {"index": 1, "language": "jpn"}]
    )
    assert (a_idx, a_lang) == (1, "jpn")

    s_idx, s_lang, s_off = jellyfin_service.runtime_selected_subtitle_stream(
        [{"index": 2, "language": "eng"}]
    )
    assert (s_idx, s_lang, s_off) == (2, "eng", False)

    assert jellyfin_service.try_set_mpv_subtitle_track(off=True) is True
    assert ("sid", "no") in mpv_sets
    assert ("sub-visibility", False) in mpv_sets

    # Verify stream_options_for_item + routes preserve full HTTP contract.
    monkeypatch.setattr(
        routes,
        "_require_jellyfin_catalog_ready",
        lambda: {"enabled": True, "running": True, "server_url": "http://jf.local"},
    )
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "provider": "jellyfin",
            "jellyfin_item_id": "item-opt-1",
            "url": "http://jf.local/Videos/item-opt-1/stream",
        },
        raising=False,
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_detail",
        lambda iid, refresh=False: {
            "item_id": iid,
            "audio_streams": [
                {"index": 0, "language": "eng", "display": "English", "is_default": True},
                {"index": 1, "language": "jpn", "display": "Japanese", "is_default": False},
            ],
            "subtitle_streams": [
                {"index": 2, "language": "eng", "display": "English", "is_default": True},
            ],
        },
    )

    client = TestClient(create_app(testing=True))
    audio_resp = client.get("/jellyfin/audio/options")
    sub_resp = client.get("/jellyfin/subtitle/options")
    assert audio_resp.status_code == 200
    assert audio_resp.json()["current_audio_stream_index"] == 1
    assert audio_resp.json()["current_audio_language"] == "jpn"
    assert sub_resp.status_code == 200
    assert sub_resp.json()["options"][0]["is_off"] is True
    assert sub_resp.json()["current_subtitle_stream_index"] == 2
    assert sub_resp.json()["current_subtitle_off"] is False

    # Validation errors on switch_audio_track / switch_subtitle_track remain intact.
    with pytest.raises(HTTPException) as bad_audio:
        jellyfin_service.switch_audio_track(-1, server_status={"server_url": "http://jf.local"})
    assert bad_audio.value.status_code == 400
    assert bad_audio.value.detail == "audio index must be non-negative"

    with pytest.raises(HTTPException) as bad_sub:
        jellyfin_service.switch_subtitle_track(-2, server_status={"server_url": "http://jf.local"})
    assert bad_sub.value.status_code == 400
    assert bad_sub.value.detail == "subtitle index must be -1 or non-negative"


@contextmanager
def _raw_scripted_server(handler):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    stop_event = threading.Event()
    port = int(srv.getsockname()[1])
    conn_threads: list[threading.Thread] = []
    conn_idx = 0

    def _accept_loop() -> None:
        nonlocal conn_idx
        while not stop_event.is_set():
            try:
                client, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn_idx += 1
            idx = conn_idx
            client.settimeout(2.0)
            t = threading.Thread(
                target=handler,
                args=(idx, client, stop_event),
                daemon=True,
                name=f"test-raw-tcp-{idx}",
            )
            conn_threads.append(t)
            t.start()

    accept_thread = threading.Thread(
        target=_accept_loop, daemon=True, name="test-raw-tcp-accept"
    )
    accept_thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        stop_event.set()
        try:
            srv.close()
        except OSError:
            pass
        accept_thread.join(timeout=2.0)
        for t in conn_threads:
            t.join(timeout=2.0)


def _total_idle_pool_connections() -> int:
    pool = url_boundary._CONNECTION_POOL
    with pool._lock:
        return sum(len(bucket) for bucket in pool._buckets.values())


def _read_raw_http_request(conn: socket.socket) -> tuple[str, bytes]:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return ("", bytes(buf))
        buf.extend(chunk)
    head_end = buf.index(b"\r\n\r\n")
    head = bytes(buf[:head_end]).decode("latin1")
    rest = bytes(buf[head_end + 4 :])
    content_length = 0
    for line in head.splitlines()[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip().lower() == "content-length":
                content_length = int(v.strip())
                break
    while len(rest) < content_length:
        chunk = conn.recv(4096)
        if not chunk:
            break
        rest += chunk
    first_line = head.splitlines()[0] if head else ""
    return (first_line, rest[:content_length])


def test_jellyfin_resume_or_replay_same_item_restores_progress_and_fifo_stop_start_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jellyfin_service.reset_command_state()
    now_a = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-resume-1",
        "jellyfin_play_session_id": "ps-resume-1",
        "url": "http://jf.local/Videos/item-resume-1/stream?PlaySessionId=ps-resume-1",
        "duration_sec": 300.0,
        "resume_pos": 0.0,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now_a), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda _props: {"pause": False, "time-pos": 42.0, "duration": 300.0},
    )
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", "http://jf.local")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "running", True)
    monkeypatch.setattr(
        jellyfin_receiver,
        "_request_context",
        lambda: SimpleNamespace(
            enabled=True,
            running=True,
            server_url="http://jf.local",
            control_token="tok",
            generation=1,
        ),
    )
    monkeypatch.setattr(
        jellyfin_receiver, "_stopped_duplicate_suppressed", lambda *_a, **_kw: False
    )

    wire_events: list[tuple[str, str]] = []
    wire_lock = threading.Lock()
    entered_blocker = threading.Event()
    release_blocker = threading.Event()
    start_done = threading.Event()
    blocker_active = False

    def _fake_post_json(_context, path: str, payload: dict, **_kw):
        item_id = str(payload.get("ItemId") or "")
        with wire_lock:
            wire_events.append((path, item_id))
        if path == "/Sessions/Playing/Progress" and blocker_active:
            entered_blocker.set()
            assert release_blocker.wait(timeout=2.0)
        elif path == "/Sessions/Playing" and item_id == "item-b":
            start_done.set()
        return f"http://jf.local{path}"

    monkeypatch.setattr(jellyfin_receiver, "_post_json_for", _fake_post_json)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_start", lambda *_a, **_kw: None)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_stopped", lambda *_a, **_kw: None)

    spawned: list[threading.Thread] = []
    defer_next_stopped = False
    deferred_stopped_threads: list[threading.Thread] = []
    orig_thread = jellyfin_service.threading.Thread

    class _CapturedThread:
        def __init__(self, *args, **kwargs):
            self._inner = orig_thread(*args, **kwargs)
            self.name = kwargs.get("name", "")
            spawned.append(self._inner)

        def start(self) -> None:
            if defer_next_stopped and self.name == "relaytv-jellyfin-stopped-hint":
                deferred_stopped_threads.append(self._inner)
                return
            self._inner.start()

    monkeypatch.setattr(jellyfin_service.threading, "Thread", _CapturedThread)

    # Part A: Stopping an item suppresses progress on that intent, then resuming/replaying
    # the exact same item_id + PlaySessionId under a new playback_intent (without calling
    # emit_playback_start_hint) restores _provided_progress_snapshot() and emit_progress_hint().
    player.claim_playback_intent()
    stopped_payload = jellyfin_service.stopped_snapshot_from_now(now_a, 42.0, 300.0)
    jellyfin_service.emit_stopped_payload(stopped_payload, now=now_a)
    for t in list(spawned):
        t.join(timeout=2.0)
        assert not t.is_alive()
    spawned.clear()

    assert jellyfin_service._provided_progress_snapshot() is None
    wire_events.clear()
    jellyfin_service.emit_progress_hint()
    assert wire_events == []

    # Simulate resume_session -> play_item -> claim_playback_intent without start hint.
    player.claim_playback_intent()
    resumed_snap = jellyfin_service._provided_progress_snapshot()
    assert isinstance(resumed_snap, dict)
    assert resumed_snap.get("ItemId") == "item-resume-1"
    assert resumed_snap.get("PlaySessionId") == "ps-resume-1"

    jellyfin_service.emit_progress_hint()
    for t in list(spawned):
        t.join(timeout=2.0)
        assert not t.is_alive()
    spawned.clear()
    assert wire_events == [("/Sessions/Playing/Progress", "item-resume-1")]

    # Part B: Strict FIFO wire ordering Stop(A) -> Start(B) even when Start(B)'s thread runs
    # before Stop(A)'s thread enters the outbound send section.
    wire_events.clear()
    blocker_active = True
    jellyfin_service.emit_progress_hint()
    try:
        assert entered_blocker.wait(timeout=2.0)
        blocker_active = False

        defer_next_stopped = True
        jellyfin_service.emit_stopped_payload(stopped_payload, now=now_a)
        defer_next_stopped = False

        now_b = {
            "provider": "jellyfin",
            "jellyfin_item_id": "item-b",
            "jellyfin_play_session_id": "ps-b",
            "url": "http://jf.local/Videos/item-b/stream?PlaySessionId=ps-b",
            "duration_sec": 200.0,
            "resume_pos": 0.0,
        }
        monkeypatch.setattr(state, "NOW_PLAYING", dict(now_b), raising=False)
        jellyfin_service.emit_playback_start_hint()
    finally:
        release_blocker.set()

    # Wait briefly to verify Start(B) remains queued behind Stop(A)'s ticket.
    assert not start_done.wait(timeout=0.05)

    for t in deferred_stopped_threads:
        t.start()
    for t in spawned:
        t.join(timeout=2.0)
        assert not t.is_alive()

    assert wire_events == [
        ("/Sessions/Playing/Progress", "item-resume-1"),
        ("/Sessions/Playing/Progress", "item-resume-1"),
        ("/Sessions/Playing/Stopped", "item-resume-1"),
        ("/Sessions/Playing", "item-b"),
        ("/Sessions/Playing/Progress", "item-b"),
    ]


def test_outbound_pool_evicts_malformed_chunked_response_socket() -> None:
    malformed_conn_closed = threading.Event()
    requests_per_conn: dict[int, int] = {}
    lock = threading.Lock()

    def _handler(idx: int, client: socket.socket, stop_event: threading.Event) -> None:
        try:
            if idx == 1:
                req_line, _ = _read_raw_http_request(client)
                if req_line:
                    with lock:
                        requests_per_conn[idx] = requests_per_conn.get(idx, 0) + 1
                    client.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: text/plain\r\n"
                        b"Transfer-Encoding: chunked\r\n"
                        b"\r\n"
                        b"ZZZ\r\nSMUGGLED"
                    )
                client.settimeout(0.05)
                while not stop_event.is_set():
                    try:
                        data = client.recv(1)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not data:
                        malformed_conn_closed.set()
                        break
                    with lock:
                        requests_per_conn[idx] = requests_per_conn.get(idx, 0) + 1
                return

            client.settimeout(0.1)
            while not stop_event.is_set():
                try:
                    req_line, _ = _read_raw_http_request(client)
                except (socket.timeout, OSError):
                    continue
                if not req_line:
                    break
                with lock:
                    count = requests_per_conn.get(idx, 0) + 1
                    requests_per_conn[idx] = count
                body = b"ok" if "/valid-1" in req_line else b"again"
                chunk = f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n0\r\n\r\n"
                client.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Transfer-Encoding: chunked\r\n"
                    b"\r\n"
                    + chunk
                )
        finally:
            try:
                client.close()
            except OSError:
                pass

    opener = url_boundary.safe_http_opener(allow_private=True)
    with _raw_scripted_server(_handler) as base_url:
        with pytest.raises(http.client.IncompleteRead):
            with opener.open(f"{base_url}/malformed", timeout=2.0) as resp:
                resp.read()

        assert malformed_conn_closed.wait(timeout=2.0)
        assert _total_idle_pool_connections() == 0

        with opener.open(f"{base_url}/valid-1", timeout=2.0) as resp2:
            assert resp2.read() == b"ok"
        assert _total_idle_pool_connections() == 1

        with opener.open(f"{base_url}/valid-2", timeout=2.0) as resp3:
            assert resp3.read() == b"again"

    assert len(requests_per_conn) == 2
    assert requests_per_conn[1] == 1
    assert requests_per_conn[2] == 2


def test_outbound_pool_does_not_retry_non_idempotent_post_after_request_sent() -> None:
    seen_methods_and_paths: list[str] = []
    lock = threading.Lock()

    def _handler(idx: int, client: socket.socket, stop_event: threading.Event) -> None:
        client.settimeout(0.1)
        try:
            while not stop_event.is_set():
                try:
                    req_line, _body = _read_raw_http_request(client)
                except (socket.timeout, OSError):
                    continue
                if not req_line:
                    break
                with lock:
                    seen_methods_and_paths.append(req_line.split(" HTTP/", 1)[0])
                if req_line.startswith("GET /seed"):
                    body = b"seeded"
                    client.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                        + body
                    )
                    continue
                if req_line.startswith("POST /submit"):
                    if idx == 1:
                        # Simulate server accepting POST on reused socket then dropping before response.
                        break
                    body = b'{"duplicate":true}'
                    client.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                        + body
                    )
                    break
                if req_line.startswith("GET /retry-ok"):
                    if idx == 2:
                        # Drop first attempt on reused socket; retry should land on idx == 3.
                        break
                    body = b"retried"
                    client.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                        + body
                    )
                    break
        finally:
            try:
                client.close()
            except OSError:
                pass

    opener = url_boundary.safe_http_opener(allow_private=True)
    with _raw_scripted_server(_handler) as base_url:
        with opener.open(
            urllib.request.Request(f"{base_url}/seed", method="GET"), timeout=2.0
        ) as resp:
            assert resp.read() == b"seeded"
        assert _total_idle_pool_connections() == 1

        post_req = urllib.request.Request(
            f"{base_url}/submit",
            data=b'{"item":"x"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises((http.client.RemoteDisconnected, ConnectionResetError)):
            opener.open(post_req, timeout=2.0)

        assert _total_idle_pool_connections() == 0
        post_calls = [item for item in seen_methods_and_paths if item == "POST /submit"]
        assert post_calls == ["POST /submit"]

        # Confirm idempotent GET still retries on a stale pooled socket.
        with opener.open(
            urllib.request.Request(f"{base_url}/seed", method="GET"), timeout=2.0
        ) as resp2:
            assert resp2.read() == b"seeded"
        with opener.open(
            urllib.request.Request(f"{base_url}/retry-ok", method="GET"), timeout=2.0
        ) as resp3:
            assert resp3.read() == b"retried"
        assert seen_methods_and_paths.count("GET /retry-ok") == 2


def test_receiver_posts_drain_and_validate_only_new_connections(monkeypatch):
    lookups = []
    address = "127.0.0.1"

    def resolve(host, port, *args, **kwargs):
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 80))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(_KeepAliveHandler, "do_POST", _KeepAliveHandler.do_GET, raising=False)
    with _running_keepalive_server() as server:
        base = f"http://receiver.pooltest.lan:{server.server_port}"
        monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", base)
        context = jellyfin_receiver._request_context()
        jellyfin_receiver._post_json_for(context, "/UserData", {"Played": True})
        jellyfin_receiver._post_no_body_for(context, "/PlayedItems")
        assert jellyfin_receiver._get_json(base + "/ping")["ok"]
        assert server.request_paths == ["/UserData", "/PlayedItems", "/ping"]
        assert len(set(server.client_ports)) == 1
        assert lookups == ["receiver.pooltest.lan"]

        url_boundary.clear_connection_pool()
        address = "169.254.169.254"
        connected = []
        monkeypatch.setattr(socket.socket, "connect", lambda sock, addr: connected.append(addr))
        with pytest.raises(urllib.error.URLError):
            jellyfin_receiver._get_json(base + "/forbidden")
        assert connected == []
        # An alternate transport has no safe connection handler of its own.
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: pytest.fail("unsafe open"))
        with pytest.raises(urllib.error.URLError):
            jellyfin_receiver._get_json(base + "/forbidden")


def test_receiver_post_drain_is_bounded_and_read_failure_does_not_retry(monkeypatch):
    response = MagicMock(status=200)
    response.__enter__.return_value = response
    response.read.side_effect = TimeoutError
    opened = MagicMock(return_value=response)
    monkeypatch.setattr(jellyfin_receiver, "_open_http", opened)
    jellyfin_receiver._post_json_for(
        jellyfin_receiver._request_context(), "http://receiver.test/UserData", {}
    )
    response.read.assert_called_once_with(64 * 1024)
    opened.assert_called_once()
