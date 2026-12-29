# SPDX-License-Identifier: GPL-3.0-only
"""Tests for Raspberry Pi hwdec recovery, googlevideo CDN redirects, and browse 404 artwork."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import threading
import time
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
import httpx
import pytest

from relaytv_app import mpv_ipc, url_boundary, youtube_stream as media
from relaytv_app.config import runtime_config
from relaytv_app.integrations import browse_service
from relaytv_app.integrations.plex_client import PlexError


@pytest.fixture(autouse=True)
def _clean_media_and_pool(monkeypatch: pytest.MonkeyPatch):
    url_boundary.clear_connection_pool()
    monkeypatch.setattr(media, "_SOURCES", OrderedDict())
    yield
    url_boundary.clear_connection_pool()


def _start_http_server(handler_cls: type[BaseHTTPRequestHandler]):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    return server, thread


def _stop_http_server(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=3.0)
    assert not thread.is_alive()


def _asgi_request(app, path: str, *, method: str = "GET", headers: dict[str, str] | None = None):
    async def _run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://relaytv") as client:
            return await client.request(method, path, headers=headers)

    return asyncio.run(_run())


def _patch_https_routing(
    monkeypatch: pytest.MonkeyPatch,
    *,
    host_to_target: dict[str, tuple[str, int | None]],
):
    """Route synthetic *.googlevideo.com HTTPS targets to local HTTP test servers.

    DNS validation and _safe_create_connection still run unmodified against the
    returned IPs so SSRF checks (allow_private=False) behave authentically.
    """
    orig_getaddrinfo = socket.getaddrinfo
    orig_connect = socket.socket.connect
    orig_safe_https = url_boundary._SafeHTTPSConnection
    connect_targets: list[tuple[str, int]] = []

    ip_to_local = {
        (ip, 443): ("127.0.0.1", local_port)
        for ip, local_port in host_to_target.values()
        if local_port is not None
    }

    class _PlaintextTestHTTPSConnection(orig_safe_https):
        response_class = url_boundary._PooledHTTPResponse

        def connect(self) -> None:
            self.sock = self._create_connection(
                (self.host, self.port), self.timeout, self.source_address
            )

    def _fake_getaddrinfo(host, port=None, *args, **kwargs):
        key = str(host or "").strip().lower().rstrip(".")
        if key in host_to_target:
            mapped_ip, _local_port = host_to_target[key]
            resolved_port = 443 if port in (None, 0) else port
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (mapped_ip, resolved_port))]
        return orig_getaddrinfo(host, port, *args, **kwargs)

    def _fake_connect(self, address):
        connect_targets.append(address)
        target = ip_to_local.get(address, address)
        return orig_connect(self, target)

    monkeypatch.setattr(url_boundary, "_SafeHTTPSConnection", _PlaintextTestHTTPSConnection)
    monkeypatch.setattr(url_boundary.socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(url_boundary.socket.socket, "connect", _fake_connect)
    return connect_targets


# ---------------------------------------------------------------------------
# 1. youtube_stream bounded SSRF-safe *.googlevideo.com/videoplayback redirects
# ---------------------------------------------------------------------------


def test_googlevideo_redirect_preserves_headers_caches_edge_and_keeps_peek_intact(
    route_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = bytes((i * 17) % 251 for i in range(2500))
    origin_hits: list[dict[str, str]] = []
    edge_hits: list[dict[str, str]] = []
    edge_mode = {"status": 206}

    class _EdgeHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            range_hdr = self.headers.get("Range", "")
            accept_enc = self.headers.get("Accept-Encoding", "")
            edge_hits.append(
                {
                    "path": self.path,
                    "range": range_hdr,
                    "accept_encoding": accept_enc,
                }
            )
            if edge_mode["status"] != 206:
                self.send_response(edge_mode["status"])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            assert range_hdr.startswith("bytes=")
            start_s, end_s = range_hdr[len("bytes=") :].split("-", 1)
            start, end = int(start_s), int(end_s)
            body = payload[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    edge_srv, edge_thread = _start_http_server(_EdgeHandler)
    edge_host = "rr3---sn-q4fzened.googlevideo.com"
    edge_url = (
        f"https://{edge_host}/videoplayback"
        f"?mime=video%2Fmp4&clen={len(payload)}&cms_redirect=yes&redirect_counter=1&sig=edgesecret"
    )

    class _OriginHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            origin_hits.append(
                {
                    "path": self.path,
                    "range": self.headers.get("Range", ""),
                    "accept_encoding": self.headers.get("Accept-Encoding", ""),
                }
            )
            self.send_response(302)
            self.send_header("Location", edge_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

    origin_srv, origin_thread = _start_http_server(_OriginHandler)
    try:
        origin_host = "rr1---sn-origin.googlevideo.com"
        _patch_https_routing(
            monkeypatch,
            host_to_target={
                origin_host: ("142.250.190.1", origin_srv.server_port),
                edge_host: ("142.250.190.2", edge_srv.server_port),
            },
        )
        monkeypatch.setattr(media, "CHUNK_BYTES", 1024)

        origin_url = (
            f"https://{origin_host}/videoplayback"
            f"?mime=video%2Fmp4&clen={len(payload)}&sig=originsecret"
        )
        proxied = media.proxy_url(origin_url)
        assert proxied is not None
        token = proxied.rsplit("/", 1)[-1]
        proxy_path = urlsplit(proxied).path

        resp = _asgi_request(route_app, proxy_path, headers={"Range": "bytes=0-2499"})
        assert resp.status_code == 206
        assert resp.content == payload
        # Chunk 1 redirected origin -> edge; chunks 2 and 3 used cached edge_url directly.
        assert len(origin_hits) == 1
        assert [h["range"] for h in edge_hits] == [
            "bytes=0-1023",
            "bytes=1024-2047",
            "bytes=2048-2499",
        ]
        assert all(h["accept_encoding"] == "identity" for h in edge_hits)
        assert media.peek_proxy_url(origin_url) == proxied
        stored = media.get_source(token)
        assert stored is not None
        assert stored.url == origin_url
        assert stored.edge_url == edge_url
        assert "edgesecret" not in repr(stored)
        assert "originsecret" not in repr(stored)

        # A second GET hits the cached edge directly without another origin 302.
        resp2 = _asgi_request(route_app, proxy_path, headers={"Range": "bytes=10-59"})
        assert resp2.status_code == 206
        assert resp2.content == payload[10:60]
        assert len(origin_hits) == 1
        assert len(edge_hits) == 4

        # Stale edge failure clears edge_url and falls back to origin -> new redirect.
        edge_mode["status"] = 410
        resp_stale_fail = _asgi_request(route_app, proxy_path, headers={"Range": "bytes=0-9"})
        assert resp_stale_fail.status_code == 502
        assert len(origin_hits) == 2
        assert media.get_source(token).edge_url == ""

        # Once edge recovers, origin redirects again and re-populates edge_url.
        edge_mode["status"] = 206
        resp3 = _asgi_request(route_app, proxy_path, headers={"Range": "bytes=0-9"})
        assert resp3.status_code == 206
        assert resp3.content == payload[:10]
        assert media.get_source(token).edge_url == edge_url
    finally:
        _stop_http_server(origin_srv, origin_thread)
        _stop_http_server(edge_srv, edge_thread)


def test_googlevideo_redirect_allows_three_hops_and_rejects_fourth(
    route_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"0123456789abcdef"
    servers: list[tuple[ThreadingHTTPServer, threading.Thread]] = []
    hits: dict[str, int] = {}

    def _make_redirect_server(name: str, target_url: str | None = None):
        hits[name] = 0

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                hits[name] += 1
                if target_url is not None:
                    self.send_response(302)
                    self.send_header("Location", target_url)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-{len(payload) - 1}/{len(payload)}")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv, thread = _start_http_server(_Handler)
        servers.append((srv, thread))
        return srv

    try:
        hop5_host = "rr5---sn-edge.googlevideo.com"
        hop4_host = "rr4---sn-edge.googlevideo.com"
        hop3_host = "rr3---sn-edge.googlevideo.com"
        hop2_host = "rr2---sn-edge.googlevideo.com"
        hop1_host = "rr1---sn-origin.googlevideo.com"

        def _url(host: str) -> str:
            return f"https://{host}/videoplayback?mime=audio%2Fwebm&clen={len(payload)}"

        hop5_srv = _make_redirect_server("hop5", None)
        hop4_srv = _make_redirect_server("hop4", None)
        hop3_srv = _make_redirect_server("hop3", _url(hop4_host))
        hop2_srv = _make_redirect_server("hop2", _url(hop3_host))
        hop1_srv = _make_redirect_server("hop1", _url(hop2_host))

        _patch_https_routing(
            monkeypatch,
            host_to_target={
                hop1_host: ("142.250.190.11", hop1_srv.server_port),
                hop2_host: ("142.250.190.12", hop2_srv.server_port),
                hop3_host: ("142.250.190.13", hop3_srv.server_port),
                hop4_host: ("142.250.190.14", hop4_srv.server_port),
                hop5_host: ("142.250.190.15", hop5_srv.server_port),
            },
        )

        # 3 hops (hop1 -> hop2 -> hop3 -> hop4) succeeds.
        proxied_ok = media.proxy_url(_url(hop1_host))
        res_ok = _asgi_request(route_app, urlsplit(proxied_ok).path)
        assert res_ok.status_code == 200
        assert res_ok.content == payload
        assert [hits[f"hop{i}"] for i in range(1, 5)] == [1, 1, 1, 1]

        # Add a 4th hop (hop4 -> hop5): hop4 redirects, hop5 must never be contacted.
        hop4_srv_redirect = _make_redirect_server("hop4_redir", _url(hop5_host))
        monkeypatch.setattr(media, "_SOURCES", OrderedDict())
        url_boundary.clear_connection_pool()
        hop3_srv_b = _make_redirect_server("hop3_b", _url(hop4_host))
        hop2_srv_b = _make_redirect_server("hop2_b", _url(hop3_host))
        hop1_srv_b = _make_redirect_server("hop1_b", _url(hop2_host))
        _patch_https_routing(
            monkeypatch,
            host_to_target={
                hop1_host: ("142.250.190.21", hop1_srv_b.server_port),
                hop2_host: ("142.250.190.22", hop2_srv_b.server_port),
                hop3_host: ("142.250.190.23", hop3_srv_b.server_port),
                hop4_host: ("142.250.190.24", hop4_srv_redirect.server_port),
                hop5_host: ("142.250.190.25", hop5_srv.server_port),
            },
        )
        proxied_too_deep = media.proxy_url(_url(hop1_host))
        res_fail = _asgi_request(route_app, urlsplit(proxied_too_deep).path)
        assert res_fail.status_code == 502
        assert hits["hop5"] == 0
    finally:
        for srv, thread in servers:
            _stop_http_server(srv, thread)


@pytest.fixture(scope="module")
def redirect_servers():
    origin = _start_http_server(BaseHTTPRequestHandler)
    target = _start_http_server(BaseHTTPRequestHandler)
    yield origin[0], target[0]
    _stop_http_server(*origin)
    _stop_http_server(*target)


@pytest.mark.parametrize(
    ("location", "dns_override"),
    [
        ("https://evil.example/videoplayback?mime=video%2Fmp4&clen=16", None),
        ("https://googlevideo.com/videoplayback?mime=video%2Fmp4&clen=16", None),
        ("https://.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=16", None),
        ("https://rr3.googlevideo.com.evil/videoplayback?mime=video%2Fmp4&clen=16", None),
        ("http://rr3---sn-q4fzened.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=16", None),
        ("https://rr3---sn-q4fzened.googlevideo.com:8443/videoplayback?mime=video%2Fmp4&clen=16", None),
        ("https://user:pass@rr3---sn-q4fzened.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=16", None),
        ("https://rr3---sn-q4fzened.googlevideo.com/other?mime=video%2Fmp4&clen=16", None),
        ("https://rr3---sn-q4fzened.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=999", None),
        (
            "https://rr3---sn-private.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=16",
            ("rr3---sn-private.googlevideo.com", "127.0.0.1"),
        ),
        (
            "https://rr3---sn-private.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=16",
            ("rr3---sn-private.googlevideo.com", "192.168.1.50"),
        ),
        (
            "https://rr3---sn-private.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=16",
            ("rr3---sn-private.googlevideo.com", "169.254.169.254"),
        ),
    ],
)
def test_googlevideo_redirect_rejects_unsafe_or_mismatched_targets(
    route_app,
    monkeypatch: pytest.MonkeyPatch,
    redirect_servers,
    location: str,
    dns_override: tuple[str, str] | None,
) -> None:
    edge_hits = 0

    class _TargetHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            nonlocal edge_hits
            edge_hits += 1
            self.send_response(206)
            self.end_headers()

    class _OriginHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

    origin_srv, target_srv = redirect_servers
    monkeypatch.setattr(origin_srv, "RequestHandlerClass", _OriginHandler)
    monkeypatch.setattr(target_srv, "RequestHandlerClass", _TargetHandler)
    origin_host = "rr1---sn-origin.googlevideo.com"
    host_map: dict[str, tuple[str, int | None]] = {
        origin_host: ("142.250.190.31", origin_srv.server_port),
        "rr3---sn-q4fzened.googlevideo.com": ("142.250.190.32", target_srv.server_port),
        "evil.example": ("142.250.190.33", target_srv.server_port),
        "googlevideo.com": ("142.250.190.34", target_srv.server_port),
        "rr3.googlevideo.com.evil": ("142.250.190.35", target_srv.server_port),
    }
    if dns_override is not None:
        host_map[dns_override[0]] = (dns_override[1], None)
    _patch_https_routing(monkeypatch, host_to_target=host_map)

    origin_url = f"https://{origin_host}/videoplayback?mime=video%2Fmp4&clen=16"
    proxied = media.proxy_url(origin_url)
    resp = _asgi_request(route_app, urlsplit(proxied).path)
    assert resp.status_code == 502
    assert resp.json() == {"detail": "upstream media unavailable"}
    assert edge_hits == 0


def test_public_opener_blocks_private_ip_at_connect_time_for_origin_and_cached_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect_attempts: list[object] = []
    looked_up_hosts: list[str] = []

    def _private_getaddrinfo(host, port=None, *_args, **_kwargs):
        looked_up_hosts.append(str(host))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", port or 443))]

    monkeypatch.setattr(url_boundary.socket, "getaddrinfo", _private_getaddrinfo)
    monkeypatch.setattr(
        url_boundary.socket.socket,
        "connect",
        lambda self, addr: connect_attempts.append(addr),
    )

    origin_source = media.StreamSource(
        url="https://rr1---sn-private.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=1024",
        size=1024,
        media_type="video/mp4",
        expires_at=time.monotonic() + 60.0,
    )
    with pytest.raises(media.StreamProxyError):
        media.fetch_chunk(origin_source, 0, 15)

    cached_edge_source = media.StreamSource(
        url="https://rr1---sn-private.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=1024",
        size=1024,
        media_type="video/mp4",
        expires_at=time.monotonic() + 60.0,
        edge_url="https://rr3---sn-private-edge.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=1024",
    )
    with pytest.raises(media.StreamProxyError):
        media.fetch_chunk(cached_edge_source, 0, 15)

    assert "rr3---sn-private-edge.googlevideo.com" in looked_up_hosts
    assert connect_attempts == []


def test_googlevideo_non_stale_edge_error_fails_fast_and_iter_stream_survives_eviction(
    route_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = bytes((i * 19) % 251 for i in range(2500))
    origin_hits = 0
    edge_ranges: list[str] = []
    edge_mode = {"kind": "normal"}

    class _EdgeHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            range_hdr = self.headers.get("Range", "")
            edge_ranges.append(range_hdr)
            kind = edge_mode["kind"]
            if kind == "http500":
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if kind == "http403":
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start_s, end_s = range_hdr[len("bytes=") :].split("-", 1)
            start, end = int(start_s), int(end_s)
            body = payload[start : end + 1]
            self.send_response(206)
            cr = f"bytes {start + 1}-{end}/{len(payload)}" if kind == "bad_range" else f"bytes {start}-{end}/{len(payload)}"
            self.send_header("Content-Range", cr)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    edge_srv, edge_thread = _start_http_server(_EdgeHandler)
    edge_host = "rr3---sn-edge-cache.googlevideo.com"
    edge_url = f"https://{edge_host}/videoplayback?mime=video%2Fmp4&clen={len(payload)}"

    class _OriginHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            nonlocal origin_hits
            origin_hits += 1
            self.send_response(302)
            self.send_header("Location", edge_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

    origin_srv, origin_thread = _start_http_server(_OriginHandler)
    try:
        origin_host = "rr1---sn-origin-cache.googlevideo.com"
        _patch_https_routing(
            monkeypatch,
            host_to_target={
                origin_host: ("142.250.190.41", origin_srv.server_port),
                edge_host: ("142.250.190.42", edge_srv.server_port),
            },
        )
        monkeypatch.setattr(media, "CHUNK_BYTES", 1024)

        origin_url = f"https://{origin_host}/videoplayback?mime=video%2Fmp4&clen={len(payload)}"
        proxied = media.proxy_url(origin_url)
        assert proxied is not None
        token = proxied.rsplit("/", 1)[-1]
        proxy_path = urlsplit(proxied).path

        # Initial fetch resolves edge_url via origin 302.
        assert _asgi_request(route_app, proxy_path, headers={"Range": "bytes=0-15"}).status_code == 206
        assert origin_hits == 1
        assert media.get_source(token).edge_url == edge_url

        # Non-stale 500 and bad Content-Range fail fast without falling back to origin.
        for bad_kind in ("http500", "bad_range"):
            edge_mode["kind"] = bad_kind
            res = _asgi_request(route_app, proxy_path, headers={"Range": "bytes=0-15"})
            assert res.status_code == 502
            assert origin_hits == 1
            assert media.get_source(token).edge_url == edge_url

        # 403 IS stale-eligible and falls back to origin once.
        edge_mode["kind"] = "http403"
        assert _asgi_request(route_app, proxy_path, headers={"Range": "bytes=0-15"}).status_code == 502
        assert origin_hits == 2
        assert media.get_source(token).edge_url == ""

        # L-2: iter_stream keeps its resolved edge_url even if _SOURCES evicts the token mid-stream.
        edge_mode["kind"] = "normal"
        edge_ranges.clear()
        source = media.get_source(token)
        assert source is not None
        first = media.fetch_chunk(source, 0, len(payload) - 1)
        assert origin_hits == 3
        stream = media.iter_stream(source, 0, len(payload) - 1, first)
        media._SOURCES.clear()
        streamed = b"".join(stream)
        assert streamed == payload
        assert origin_hits == 3
        assert edge_ranges == ["bytes=0-1023", "bytes=1024-2047", "bytes=2048-2499"]
    finally:
        _stop_http_server(origin_srv, origin_thread)
        _stop_http_server(edge_srv, edge_thread)


# ---------------------------------------------------------------------------
# 2. mpv_ipc.read_mpv_failure_reason clears recovered auto-safe probe lines
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "recovery_line",
    [
        "[   0.250][v][vd] Selected decoder: h264 (H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10)",
        "[   0.250][v][vd] Using software decoding.",
        "[   0.250][v][vd] Using hardware decoding (vaapi).",
        "[   0.250][v][vd] Falling back to software decoding.",
        "[   0.250][v][vd] Attempting next decoding method.",
        "[   0.260][i][cplayer] VO: [gpu] 1920x1080 yuv420p",
    ],
)
def test_read_mpv_failure_reason_clears_recovered_auto_safe_probe_errors(
    tmp_path: Path, recovery_line: str
) -> None:
    log_path = tmp_path / "mpv.log"
    log_path.write_text(
        "\n".join(
            [
                "[   0.100][e][ffmpeg] Cannot load libcuda.so.1",
                "[   0.101][e][ffmpeg] Could not dynamically load CUDA",
                "[   0.110][e][vaapi] libva: vaGetDriverNames() failed with unknown libva error",
                "[   0.120][e][vulkan] Device does not support the VK_KHR_video_decode_queue extension",
                "[   0.121][e][vd] Failed setup for format vulkan: hwaccel initialisation returned error.",
                recovery_line,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert mpv_ipc.read_mpv_failure_reason(str(log_path)) == ""


def test_read_mpv_failure_reason_retains_real_errors_and_unrecovered_probe_fallback(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "mpv.log"

    # Real error after recovery is still reported and scrubbed.
    log_path.write_text(
        "\n".join(
            [
                "[   0.100][e][ffmpeg] Cannot load libcuda.so.1",
                "[   0.200][v][vd] Selected decoder: h264",
                "[   1.500][e][stream] Failed to open https://rr1.googlevideo.com/videoplayback?sig=SECRET",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    reason = mpv_ipc.read_mpv_failure_reason(str(log_path))
    assert reason == "stream: Failed to open <url>"
    assert "SECRET" not in reason

    # AO alone must NOT clear unrecovered video hwdec probe errors; fallback still surfaces them.
    log_path.write_text(
        "\n".join(
            [
                "[   0.100][e][ffmpeg] Cannot load libcuda.so.1",
                "[   0.120][e][vd] Failed setup for format vulkan: hwaccel initialisation returned error.",
                "[   0.150][i][cplayer] AO: [alsa] 48000Hz stereo 2ch s16",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert (
        mpv_ipc.read_mpv_failure_reason(str(log_path))
        == "vd: Failed setup for format vulkan: hwaccel initialisation returned error."
    )

    # Pre-probe real error survives subsequent probe + recovery.
    log_path.write_text(
        "\n".join(
            [
                "[   0.050][f][cplayer] Audio device stalled",
                "[   0.100][e][ffmpeg] Cannot load libcuda.so.1",
                "[   0.200][v][vd] Using software decoding.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert mpv_ipc.read_mpv_failure_reason(str(log_path)) == "cplayer: Audio device stalled"


# ---------------------------------------------------------------------------
# 3. browse_service.fetch_server_artwork preserves upstream 404
# ---------------------------------------------------------------------------


def test_browse_artwork_preserves_upstream_404_across_jf_and_custom_servers(
    route_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAYTV_API_TOKEN", raising=False)
    runtime_config.refresh_from_env()
    mode = {"status": 404}
    png_bytes = b"\x89PNG\r\n\x1a\n"

    class _ArtworkHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            status = mode["status"]
            if status != 200:
                body = b"Not Found" if status == 404 else b"Server Error"
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png_bytes)))
            self.end_headers()
            self.wfile.write(png_bytes)

    srv, thread = _start_http_server(_ArtworkHandler)
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        servers = [
            {
                "id": "jf_primary",
                "type": "jellyfin",
                "origin": "primary",
                "enabled": True,
                "server_url": base,
            },
            {
                "id": "srv_custom_jf",
                "type": "emby",
                "origin": "custom",
                "enabled": True,
                "server_url": base,
                "api_key": "emby-secret",
                "user_id": "u1",
            },
            {
                "id": "srv_custom_plex",
                "type": "plex",
                "origin": "custom",
                "enabled": True,
                "server_url": base,
                "token": "plex-secret",
            },
        ]
        monkeypatch.setattr(browse_service, "_collect_configured_servers", lambda **kw: servers)
        monkeypatch.setattr(browse_service, "_CUSTOM_JF_SESSIONS", {})
        monkeypatch.setattr(
            browse_service.jellyfin_receiver,
            "_catalog_request_inputs",
            lambda: (base, "jf-primary-secret", "u-primary", browse_service.jellyfin_receiver.config_generation()),
        )

        client = TestClient(route_app)
        cases = [
            ("jf_primary", "/Items/item123/Images/Primary"),
            ("srv_custom_jf", "/Items/item456/Images/Primary"),
            ("srv_custom_plex", "/library/metadata/789/thumb/1"),
        ]

        # Upstream 404 -> HTTP 404 (not 502).
        mode["status"] = 404
        for server_id, art_path in cases:
            with pytest.raises(PlexError) as exc_404:
                browse_service.fetch_server_artwork(server_id, art_path)
            assert exc_404.value.status_code == 404
            if server_id != "srv_custom_plex":
                assert exc_404.value.code == "browse_artwork_not_found"
            res = client.get(f"/browse/artwork/{server_id}", params={"path": art_path})
            assert res.status_code == 404, (server_id, res.text)

        # Upstream 500 -> HTTP 502.
        mode["status"] = 500
        for server_id, art_path in cases:
            with pytest.raises(PlexError) as exc_500:
                browse_service.fetch_server_artwork(server_id, art_path)
            assert exc_500.value.status_code == 502
            assert exc_500.value.code == "browse_artwork_unavailable"
            res = client.get(f"/browse/artwork/{server_id}", params={"path": art_path})
            assert res.status_code == 502, (server_id, res.text)

        # Upstream 200 PNG -> HTTP 200.
        mode["status"] = 200
        for server_id, art_path in cases:
            res = client.get(f"/browse/artwork/{server_id}", params={"path": art_path})
            assert res.status_code == 200
            assert res.content == png_bytes

        # Network / connection failure -> HTTP 502.
        _stop_http_server(srv, thread)
        srv = None  # type: ignore[assignment]
        url_boundary.clear_connection_pool()
        for server_id, art_path in cases:
            res = client.get(f"/browse/artwork/{server_id}", params={"path": art_path})
            assert res.status_code == 502
    finally:
        if srv is not None:
            _stop_http_server(srv, thread)


def test_custom_jf_artwork_reauths_once_on_401_and_preserves_404(
    route_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAYTV_API_TOKEN", raising=False)
    runtime_config.refresh_from_env()
    png_bytes = b"\x89PNG\r\n\x1a\n"
    state = {"auth_calls": 0, "image_status": 200}

    class _ReauthHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if urlsplit(self.path).path == "/Users/AuthenticateByName":
                state["auth_calls"] += 1
                body = json.dumps(
                    {"AccessToken": "fresh-token", "User": {"Id": "u1"}}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            tok = self.headers.get("X-Emby-Token") or ""
            if tok != "fresh-token":
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if state["image_status"] == 404:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png_bytes)))
            self.end_headers()
            self.wfile.write(png_bytes)

    srv, thread = _start_http_server(_ReauthHandler)
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        server = {
            "id": "srv_reauth",
            "type": "jellyfin",
            "origin": "custom",
            "enabled": True,
            "server_url": base,
            "username": "alice",
            "password": "pw",
            "user_id": "u1",
        }
        sessions: dict[str, dict[str, object]] = {
            "srv_reauth": {"base": base, "token": "expired-token", "user_id": "u1"}
        }
        monkeypatch.setattr(browse_service, "_collect_configured_servers", lambda **kw: [server])
        monkeypatch.setattr(browse_service, "_CUSTOM_JF_SESSIONS", sessions)
        client = TestClient(route_app)

        res_ok = client.get(
            "/browse/artwork/srv_reauth", params={"path": "/Items/m1/Images/Primary"}
        )
        assert res_ok.status_code == 200
        assert res_ok.content == png_bytes
        assert state["auth_calls"] == 1

        # Re-seed expired token and verify a 404 after re-auth propagates as 404.
        sessions["srv_reauth"] = {"base": base, "token": "expired-token", "user_id": "u1"}
        state["image_status"] = 404
        res_404 = client.get(
            "/browse/artwork/srv_reauth", params={"path": "/Items/m1/Images/Primary"}
        )
        assert res_404.status_code == 404
        assert state["auth_calls"] == 2

        sessions["srv_reauth"] = {"base": base, "token": "expired-token", "user_id": "u1"}
        with pytest.raises(PlexError) as exc_404:
            browse_service.fetch_server_artwork("srv_reauth", "/Items/m1/Images/Primary")
        assert exc_404.value.status_code == 404
        assert exc_404.value.code == "browse_artwork_not_found"
        assert state["auth_calls"] == 3
    finally:
        _stop_http_server(srv, thread)

# ---------------------------------------------------------------------------
# 4. Jellyfin arm_safe direct play, PlaybackInfo DeviceProfile, and ApiKey HLS
# ---------------------------------------------------------------------------


def test_arm_safe_native_qt_direct_plays_sdr_h264_and_transcodes_hevc_or_missing_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app import player, video_profile
    from relaytv_app.integrations import jellyfin_receiver, jellyfin_service

    monkeypatch.delenv("RELAYTV_JELLYFIN_NATIVE_AUTO_TRANSCODE", raising=False)
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: True)

    pi4_profile = {
        "decode_profile": "arm_safe",
        "arch": "aarch64",
        "pi_generation": 4,
        "av1_allowed": False,
        "av1_hwdec": False,
        "display_cap_height": 1080,
    }
    assert jellyfin_service.native_auto_transcode_guard_active(profile=pi4_profile) is False
    assert (
        jellyfin_service.native_auto_transcode_guard_active(
            profile={"decode_profile": "software"}
        )
        is True
    )
    monkeypatch.setenv("RELAYTV_JELLYFIN_NATIVE_AUTO_TRANSCODE", "1")
    assert jellyfin_service.native_auto_transcode_guard_active(profile=pi4_profile) is True
    monkeypatch.delenv("RELAYTV_JELLYFIN_NATIVE_AUTO_TRANSCODE", raising=False)

    monkeypatch.setattr(video_profile, "get_profile", lambda: dict(pi4_profile))
    sdr_h264_detail = {
        "item_id": "street-fighter",
        "type": "movie",
        "video_codec": "h264",
        "video_profile": "High",
        "video_height": 1012,
        "video_bit_depth": 8,
        "video_bitrate": 5_313_581,
        "video_range": "SDR",
        "video_range_type": "SDR",
        "audio_streams": [{"index": 1, "language": "eng", "codec": "ac3"}],
        "subtitle_streams": [],
    }
    monkeypatch.setattr(
        jellyfin_receiver, "get_item_detail", lambda _iid, **_kw: dict(sdr_h264_detail)
    )
    direct_sel = jellyfin_service.select_playback_url(
        item_id="street-fighter",
        source_url="",
        server_url="http://10.55.55.2:8096",
        api_key="session-tok",
        settings={"jellyfin_playback_mode": "auto"},
    )
    assert direct_sel["mode"] == "direct"
    assert direct_sel["reason"] == "direct_ok"
    assert "/Videos/street-fighter/stream?" in direct_sel["url"]
    assert "static=true" in direct_sel["url"]

    # 1080p HEVC on Pi 4 still transcodes via codec_requires_transcode.
    hevc_detail = {**sdr_h264_detail, "video_codec": "hevc", "video_height": 1080}
    monkeypatch.setattr(
        jellyfin_receiver, "get_item_detail", lambda _iid, **_kw: dict(hevc_detail)
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "resolve_playback_url",
        lambda _iid, **_kw: {
            "url": "http://10.55.55.2:8096/Videos/hevc-1/master.m3u8?ApiKey=session-tok&PlaySessionId=ps-1",
            "method": "transcode",
            "media_source_id": "hevc-1",
            "play_session_id": "ps-1",
        },
    )
    hevc_sel = jellyfin_service.select_playback_url(
        item_id="hevc-1",
        source_url="",
        server_url="http://10.55.55.2:8096",
        api_key="session-tok",
        settings={"jellyfin_playback_mode": "auto"},
    )
    assert hevc_sel["mode"] == "transcode"
    assert hevc_sel["reason"] == "software_decode_high_cost"
    assert hevc_sel["play_session_id"] == "ps-1"

    # Empty detail lookup still falls back to compatibility transcode.
    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", lambda _iid, **_kw: {})
    monkeypatch.setattr(jellyfin_receiver, "resolve_playback_url", lambda _iid, **_kw: {})
    monkeypatch.setattr(
        jellyfin_receiver, "status", lambda: {"device_id": "relaytv-pi4-dev"}
    )
    fallback_sel = jellyfin_service.select_playback_url(
        item_id="unknown-1",
        source_url="",
        server_url="http://10.55.55.2:8096",
        api_key="session-tok",
        settings={"jellyfin_playback_mode": "auto"},
    )
    assert fallback_sel["mode"] == "transcode"
    assert fallback_sel["reason"] == "auto_no_detail"
    assert fallback_sel["method"] == "fallback_master"
    assert "ApiKey=session-tok" in fallback_sel["url"]
    assert "api_key=" not in fallback_sel["url"]
    assert "DeviceId=relaytv-pi4-dev" in fallback_sel["url"]


def test_jellyfin_playback_info_sends_device_profile_and_authenticates_hls_apikey(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib.parse import parse_qsl

    from relaytv_app import public_media, state as app_state, video_profile
    from relaytv_app.integrations import jellyfin_receiver, jellyfin_service

    monkeypatch.setattr(url_boundary, "is_allowed_outbound_http_url", lambda _u: True)
    playback_bodies: list[dict[str, object]] = []
    hls_queries: list[dict[str, str]] = []

    class _StrictJellyfinHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            body = json.loads(raw)
            if "/PlaybackInfo" in self.path:
                playback_bodies.append(body)
                dp = body.get("DeviceProfile") if isinstance(body, dict) else None
                tc_profiles = (
                    dp.get("TranscodingProfiles")
                    if isinstance(dp, dict) and isinstance(dp.get("TranscodingProfiles"), list)
                    else []
                )
                has_hls_h264 = any(
                    isinstance(p, dict)
                    and p.get("Protocol") == "hls"
                    and "h264" in str(p.get("VideoCodec") or "")
                    for p in tc_profiles
                )
                # Authentic Jellyfin StreamBuilder behavior: without DeviceProfile
                # TranscodingProfiles, TranscodingUrl is null.
                transcode_url = (
                    "/Videos/item-tc/master.m3u8?MediaSourceId=ms-tc&PlaySessionId=ps-live-1"
                    if has_hls_h264 and not body.get("EnableDirectPlay")
                    else None
                )
                resp_payload = json.dumps(
                    {
                        "PlaySessionId": "ps-live-1",
                        "MediaSources": [
                            {
                                "Id": "ms-tc",
                                "SupportsTranscoding": True,
                                "TranscodingUrl": transcode_url,
                                "DirectStreamUrl": None,
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_payload)))
                self.end_headers()
                self.wfile.write(resp_payload)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            parsed = urlsplit(self.path)
            q = dict(parse_qsl(parsed.query, keep_blank_values=True))
            hls_queries.append(q)
            # Authentic Jellyfin 10.9+ DynamicHlsController behavior: PascalCase
            # ApiKey succeeds, lowercase api_key alone returns 401.
            if q.get("ApiKey") != "user-session-tok":
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            playlist = b"#EXTM3U\nmain.m3u8?ApiKey=user-session-tok\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(playlist)))
            self.end_headers()
            self.wfile.write(playlist)

    srv, thread = _start_http_server(_StrictJellyfinHandler)
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        monkeypatch.setattr(
            jellyfin_receiver,
            "_catalog_request_inputs",
            lambda: (base, "user-session-tok", "21fe4ebb571840af92e9862a8c432a34", jellyfin_receiver.config_generation()),
        )
        monkeypatch.setattr(
            jellyfin_receiver,
            "_build_emby_headers",
            lambda token="": {"X-Emby-Token": token},
        )

        # 1) Primary Jellyfin resolve_playback_url sends DeviceProfile and injects ApiKey.
        resolved_primary = jellyfin_receiver.resolve_playback_url(
            "item-tc",
            prefer_transcode=True,
            media_source_id="ms-tc",
            max_height=1080,
            max_streaming_bitrate=18_000_000,
        )
        assert resolved_primary["method"] == "transcode"
        assert resolved_primary["play_session_id"] == "ps-live-1"
        assert "ApiKey=user-session-tok" in str(resolved_primary["url"])
        with httpx.Client() as http_client:
            r_primary = http_client.get(str(resolved_primary["url"]))
            assert r_primary.status_code == 200

        # 2) Custom Jellyfin _resolve_custom_jf_playback_url sends DeviceProfile and injects ApiKey.
        monkeypatch.setattr(
            video_profile,
            "get_profile",
            lambda: {"decode_profile": "arm_safe", "pi_generation": 4, "av1_allowed": False},
        )
        monkeypatch.setattr(
            browse_service,
            "_open_custom_jf_request",
            lambda req, timeout=5.0: url_boundary.safe_http_opener(allow_private=True).open(
                req, timeout=timeout
            ),
        )
        custom_srv = {
            "id": "srv_custom",
            "type": "jellyfin",
            "enabled": True,
            "server_url": base,
            "api_key": "user-session-tok",
            "user_id": "21fe4ebb571840af92e9862a8c432a34",
        }
        resolved_custom = browse_service._resolve_custom_jf_playback_url(
            custom_srv,
            "item-tc",
            detail={"video_codec": "av1", "video_height": 1080, "video_bit_depth": 8},
            media_source_id="ms-tc",
            settings={"jellyfin_playback_mode": "auto"},
        )
        assert resolved_custom["mode"] == "transcode"
        assert resolved_custom["play_session_id"] == "ps-live-1"
        assert "ApiKey=user-session-tok" in resolved_custom["url"]
        with httpx.Client() as http_client:
            r_custom = http_client.get(resolved_custom["url"])
            assert r_custom.status_code == 200

        assert len(playback_bodies) == 2
        # Custom Jellyfin empty detail also falls back to auto_no_detail transcode.
        resolved_custom_nodetail = browse_service._resolve_custom_jf_playback_url(
            custom_srv,
            "item-tc",
            detail={},
            settings={"jellyfin_playback_mode": "auto"},
        )
        assert resolved_custom_nodetail["mode"] == "transcode"
        assert resolved_custom_nodetail["reason"] == "auto_no_detail"

        # 3) normalize_source_url promotes same-origin m3u8 api_key -> ApiKey, never touches foreign URLs.
        promoted = jellyfin_service.normalize_source_url(
            f"{base}/Videos/item-tc/master.m3u8?MediaSourceId=ms-tc&api_key=user-session-tok",
            server_url=base,
            api_key="user-session-tok",
        )
        assert "ApiKey=user-session-tok" in promoted
        assert "api_key=" not in promoted
        foreign = "http://other.example:8096/Videos/item-tc/master.m3u8?api_key=foreign-tok"
        assert (
            jellyfin_service.normalize_source_url(
                foreign, server_url=base, api_key="user-session-tok"
            )
            == foreign
        )

        # 4) Sensitive query redaction strips PascalCase ApiKey across state & public_media.
        assert (
            app_state._sanitize_thumb_ref(
                "http://jf.example/Items/1/Images/Primary?ApiKey=user-session-tok&tag=t1"
            )
            == "http://jf.example/Items/1/Images/Primary?tag=t1"
        )
        redacted = public_media.public_media_item(
            {"url": f"{base}/Videos/item-tc/master.m3u8?ApiKey=user-session-tok&MediaSourceId=ms-tc"}
        )
        assert "user-session-tok" not in str(redacted)
    finally:
        _stop_http_server(srv, thread)


# ---------------------------------------------------------------------------
# 5. Empty or non-Netscape cookies.txt resilience for peer handoffs / yt-dlp
# ---------------------------------------------------------------------------


def test_empty_or_invalid_cookies_file_does_not_break_non_youtube_resolve_or_settings_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import subprocess

    from relaytv_app import resolver, settings_registry

    empty_cookies = tmp_path / "cookies.txt"
    empty_cookies.write_bytes(b"")
    monkeypatch.setenv("YTDLP_COOKIES", str(empty_cookies))
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})

    # 1) 0-byte cookies.txt is omitted from base args and reported unconfigured in /settings.
    base_args = resolver.build_ytdlp_base_args()
    assert "--cookies" not in base_args
    client_view = settings_registry.redact_settings_for_client(
        {"youtube_cookies_path": str(empty_cookies)}
    )
    assert client_view["youtube_cookies_configured"] is False

    # 2) Non-empty malformed cookies.txt retries once without --cookies on non-YouTube providers
    #    (such as BitChute peer handoffs) instead of failing with HTTP 400.
    bad_cookies = tmp_path / "bad-cookies.txt"
    bad_cookies.write_text('{"not": "netscape"}\n', encoding="utf-8")
    monkeypatch.setenv("YTDLP_COOKIES", str(bad_cookies))
    invocations: list[list[str]] = []

    def _fake_run(cmd, check=False, timeout=None):
        invocations.append(list(cmd))
        if "--cookies" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                1,
                "",
                f"ERROR: '{bad_cookies}' does not look like a Netscape format cookies file\n",
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            "https://seed123.bitchute.com/video.mp4\n",
            "",
        )

    monkeypatch.setattr(resolver, "run", _fake_run)
    proc, used_args, _challenged = resolver._run_ytdlp_provider_command(
        "https://www.bitchute.com/video/PK4pxM8wfzbM/",
        resolver.build_ytdlp_base_args(),
        ["-g"],
        timeout=10,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "https://seed123.bitchute.com/video.mp4"
    assert len(invocations) == 2
    assert "--cookies" in invocations[0]
    assert "--cookies" not in invocations[1]
    assert "--cookies" not in used_args
