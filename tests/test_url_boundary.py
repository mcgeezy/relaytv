# SPDX-License-Identifier: GPL-3.0-only
"""One parser for the hostname/port boundary (F03, F14).

Input validation and public serialization used different parsers, and provider
classification used substrings. Two defects lived in the gap: a malformed port
was accepted at ingestion and raised at serialization, and lookalike domains
classified as real providers.
"""

import http.server
import socket
import threading
import urllib.error
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from relaytv_app import public_media, state, thumb_cache, url_boundary
from relaytv_app.main import create_app
from relaytv_app.resolver import (
    is_youtube_url,
    provider_from_url,
    validate_user_url,
    youtube_id_from_url,
)


# --- the parser --------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://host:99999/a",  # port out of range
        "http://host:abc/a",  # port not an integer
        "http://host:-1/a",
        "http://[::1/a",  # unterminated IPv6 literal
        "http://169.254.169.254\\@example.com/",  # WHATWG backslash authority confusion
        "https://example.com\\@169.254.169.254/path",
        "http://host\\evil.test:8080/a",
    ],
)
def test_malformed_urls_do_not_parse(url: str) -> None:
    assert url_boundary.parse_url(url) is None


def test_parser_never_raises_on_hostile_input() -> None:
    for value in ("", None, 0, [], "http://" + "a" * 5000, "::::", "http://:::80/a"):
        url_boundary.parse_url(value)  # must not raise


def test_relative_and_ipv6_urls_parse() -> None:
    relative = url_boundary.parse_url("/media/uploads/u_1/a.mp4")
    assert relative is not None
    assert relative.scheme == "" and relative.hostname == ""

    ipv6 = url_boundary.parse_url("http://[::1]:8080/a")
    assert ipv6 is not None
    assert ipv6.hostname == "::1"
    assert ipv6.port == 8080
    # Re-bracketed when rebuilt, or the URL stops being parseable.
    assert ipv6.netloc == "[::1]:8080"


@pytest.mark.parametrize(
    "host,domain,expected",
    [
        ("youtube.com", "youtube.com", True),
        ("www.youtube.com", "youtube.com", True),
        ("m.youtube.com", "youtube.com", True),
        ("YouTube.COM", "youtube.com", True),
        ("youtube.com.", "youtube.com", True),
        # The two shapes the old matcher got wrong.
        ("youtube.com.phish.co", "youtube.com", False),
        ("evil-youtube.com", "youtube.com", False),
        # endswith alone is not enough: this has no dot boundary.
        ("evilrumble.com", "rumble.com", False),
        ("", "youtube.com", False),
        ("youtube.com", "", False),
    ],
)
def test_host_matches_requires_a_dot_boundary(host, domain, expected) -> None:
    assert url_boundary.host_matches(host, domain) is expected


# --- F03: ingestion rejects what serialization cannot represent ---------------


@pytest.mark.parametrize(
    "url",
    [
        "http://host:99999/a",
        "http://host:abc/a",
        "http://[::1/a",
        "http://:80/a",
        "http://user@:9/a",
        "http://169.254.169.254\\@example.com/",
        "http://255.255.255.255/stream.mp4",
        "http://[::ffff:0:169.254.169.254]/meta",
        "http://[::ffff:0:0.0.0.0]/stream.mp4",
        "http://[::ffff:0:255.255.255.255]/stream.mp4",
    ],
)
def test_malformed_urls_are_rejected_at_ingestion(url: str) -> None:
    with pytest.raises(HTTPException) as excinfo:
        validate_user_url(url)
    assert excinfo.value.status_code == 400


@pytest.mark.parametrize(
    "url",
    [
        "https://youtu.be/dQw4w9WgXcQ",
        "https://host.test:8443/a",
        "http://[::1]:8080/a",
        "http://192.168.1.5:8787/x",
    ],
)
def test_valid_urls_still_pass_ingestion(url: str) -> None:
    assert validate_user_url(url) == url


def test_serialization_never_raises_on_a_poisoned_value() -> None:
    """The migration case: bad values are already on disk from before the guard."""
    for url in ("http://host:99999/a", "http://host:abc/a", "http://[::1/a"):
        assert public_media.sanitize_public_url(url) == ""


def test_serialization_behavior_is_otherwise_unchanged() -> None:
    # Credentials and signing parameters still stripped.
    assert (
        public_media.sanitize_public_url("https://u:p@host.test/a?token=T&x=1")
        == "https://host.test/a?x=1"
    )
    # Ports, IPv6, and non-network URLs preserved exactly as before.
    assert (
        public_media.sanitize_public_url("https://host.test:8443/a") == "https://host.test:8443/a"
    )
    assert public_media.sanitize_public_url("http://[::1]:8080/a") == "http://[::1]:8080/a"
    assert (
        public_media.sanitize_public_url("/media/uploads/u_1/a.mp4") == "/media/uploads/u_1/a.mp4"
    )
    assert public_media.sanitize_public_url("//cdn.test/p.jpg") == "//cdn.test/p.jpg"
    assert public_media.sanitize_public_url("file:///data/x.mp4") == "file:///data/x.mp4"
    # An authority with no hostname is omitted, not echoed: the raw form can
    # still carry the credentials this function exists to remove.
    assert public_media.sanitize_public_url("http://user@:9/a") == ""


def test_poisoned_queue_item_does_not_break_public_payloads(monkeypatch) -> None:
    """One bad item used to fail /queue, /status, /history for every client."""
    poisoned = {"url": "http://host:99999/a", "title": "poisoned", "provider": "other"}
    healthy = {"url": "https://youtu.be/abc123", "title": "fine", "provider": "youtube"}

    monkeypatch.setattr(state, "QUEUE", [poisoned, healthy], raising=False)
    monkeypatch.setattr(state, "NOW_PLAYING", dict(poisoned), raising=False)
    monkeypatch.setattr(state, "HISTORY", [dict(poisoned)], raising=False)

    client = TestClient(create_app(testing=True))
    for path in ("/queue", "/status", "/history"):
        response = client.get(path)
        assert response.status_code == 200, f"{path} failed on a poisoned item"
        # The healthy item is still served alongside it.
        assert "host:99999" not in response.text


# --- F14: provider classification --------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://evil-youtu.com/x",
        "https://youtube.com.phish.co/v",
        "https://rumble.com.evil.net/x",
        "https://evilrumble.com/x",
        "https://nottwitch.tv.attacker.io/x",
        "https://tiktok.com.evil.test/x",
        "https://vimeo.com.evil.test/x",
        "https://lbry.tv.evil.test/x",
    ],
)
def test_lookalike_domains_are_not_real_providers(url: str) -> None:
    assert provider_from_url(url) == "other"
    assert is_youtube_url(url) is False


@pytest.mark.parametrize(
    "url,provider",
    [
        ("https://www.youtube.com/watch?v=a", "youtube"),
        ("https://youtu.be/a", "youtube"),
        ("https://m.youtube.com/watch?v=a", "youtube"),
        ("https://music.youtube.com/watch?v=a", "youtube"),
        # Matched by the substring test this replaces; kept deliberately.
        ("https://www.youtube-nocookie.com/embed/a", "youtube"),
        ("https://www.youtubekids.com/watch?v=a", "youtube"),
        ("https://rumble.com/v1.html", "rumble"),
        ("https://www.twitch.tv/x", "twitch"),
        ("https://vm.tiktok.com/x", "tiktok"),
        ("https://www.bitchute.com/video/x", "bitchute"),
        ("https://odysee.com/@a/b", "odysee"),
        ("https://lbry.tv/@a/b", "odysee"),
        ("https://vimeo.com/123", "vimeo"),
        ("https://player.vimeo.com/video/123", "vimeo"),
        ("https://example.com/a.mp4", "other"),
        ("http://host:99999/a", "other"),
    ],
)
def test_real_provider_classification_is_unchanged(url: str, provider: str) -> None:
    assert provider_from_url(url) == provider


@pytest.mark.parametrize(
    "url,video_id",
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://m.youtube.com/shorts/jNQXAC9IVRw", "jNQXAC9IVRw"),
        ("https://www.youtube.com/embed/aqz-KE-bpKQ", "aqz-KE-bpKQ"),
        ("https://www.youtube.com/live/feiF4mTzfsU", "feiF4mTzfsU"),
        # Must strictly enforce ^[A-Za-z0-9_-]{11}$ and reject traversal/injection chars.
        ("https://m.youtube.com/shorts/abc123", None),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQextra", None),
        ("https://www.youtube.com/watch?v=../../admin", None),
        ("https://www.youtube.com/watch?v=dQw4w9Wg.cQ", None),
        ("https://www.youtube.com/watch?v=dQw4w9Wg%2fQ", None),
        ("https://www.youtube.com/watch?v=dQw4w9Wg cQ", None),
        ("https://youtu.be/dQw4w9Wg?x=", None),
        ("https://youtu.be/dQw4w9Wg\\cQ", None),
        # A lookalike must not yield an id an attacker chose.
        ("https://youtube.com.phish.co/watch?v=dQw4w9WgXcQ", None),
        ("https://evil-youtu.be/watch?v=dQw4w9WgXcQ", None),
    ],
)
def test_youtube_id_extraction_respects_the_boundary(url: str, video_id) -> None:
    assert youtube_id_from_url(url) == video_id


# --- connect-time DNS rebinding & socket safety -------------------------------


@pytest.mark.parametrize("thumbnail", [False, True])
@pytest.mark.parametrize("redirect", [False, True])
def test_rebinding_cannot_connect_to_forbidden_address(monkeypatch, tmp_path, thumbnail, redirect):
    url_boundary.clear_connection_pool()
    origin_host = "origin.attacker.invalid-tld"
    target = "rebind.attacker.invalid-tld"
    answers = []
    connections = []
    original_resolve = socket.getaddrinfo
    original_connect = socket.socket.connect

    def resolve(host, port, *args, **kwargs):
        if host == origin_host:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 80))]
        if host != target:
            return original_resolve(host, port, *args, **kwargs)
        ip = "93.184.216.34" if not answers else "169.254.169.254"
        answers.append(ip)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 80))]

    def connect(sock, address):
        connections.append(address[0])
        if address[0] == "169.254.169.254":
            raise OSError("Review test intercepted forbidden connection")
        if address[0] == "93.184.216.34":
            return original_connect(sock, ("127.0.0.1", address[1]))
        return original_connect(sock, address)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://{target}/image.jpg")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", connect)
    # A proxy would resolve the destination remotely, bypassing this policy.
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    url = (
        f"http://{origin_host}:{server.server_port}/redirect"
        if redirect
        else f"http://{target}/image.jpg"
    )
    try:
        if not thumbnail and not redirect:
            assert url_boundary.is_allowed_outbound_http_url(url) is True
        with pytest.raises(urllib.error.URLError):
            if thumbnail:
                thumb_cache._download_to(url, str(tmp_path / "image.jpg"))
            else:
                url_boundary.safe_urlopen(url, timeout=2)
        assert answers == ["93.184.216.34", "169.254.169.254"]
        assert "169.254.169.254" not in connections
        if redirect:
            assert connections == ["93.184.216.34"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_safe_https_connection_preserves_tls_hostname(monkeypatch):
    sock = MagicMock()
    context = MagicMock()
    monkeypatch.setattr(url_boundary, "_safe_create_connection", lambda *_a, **_kw: sock)
    conn = url_boundary._SafeHTTPSConnection("media.example.org", context=context)
    conn.connect()
    context.wrap_socket.assert_called_once_with(sock, server_hostname="media.example.org")


def test_safe_connection_falls_back_when_ipv6_sockets_are_unavailable(monkeypatch):
    sock = MagicMock()

    def make_socket(family, *_args):
        if family == socket.AF_INET6:
            raise OSError("IPv6 is unavailable")
        return sock

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 80, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80)),
        ],
    )
    monkeypatch.setattr(socket, "socket", make_socket)
    assert url_boundary._safe_create_connection(("media.example.org", 80), timeout=2) is sock
    sock.connect.assert_called_once_with(("127.0.0.1", 80))


def test_forbidden_ip_obj_covers_siit_ipv4_translated_broadcast_and_loopback_policy() -> None:
    # Always forbidden regardless of allow_private.
    for always_bad in (
        "255.255.255.255",
        "[::ffff:255.255.255.255]",
        "[::ffff:0:169.254.169.254]",
        "[::ffff:0:0.0.0.0]",
        "[::ffff:0:255.255.255.255]",
    ):
        assert url_boundary.is_forbidden_ip_literal(always_bad, allow_private=True) is True
        assert url_boundary.is_forbidden_ip_literal(always_bad, allow_private=False) is True

    # SIIT private/loopback blocked when allow_private=False or allow_loopback=False.
    assert (
        url_boundary.is_forbidden_ip_literal("[::ffff:0:192.168.1.10]", allow_private=False)
        is True
    )
    assert (
        url_boundary.is_forbidden_ip_literal(
            "[::ffff:0:127.0.0.1]", allow_private=True, allow_loopback=False
        )
        is True
    )
    assert (
        url_boundary.is_forbidden_ip_literal(
            "[::ffff:127.0.0.1]", allow_private=True, allow_loopback=False
        )
        is True
    )


def test_safe_redirect_handler_strips_credentials_on_cross_origin_redirects() -> None:
    import urllib.request

    url_boundary.clear_connection_pool()
    seen_b: list[dict[str, str]] = []
    seen_a_final: list[dict[str, str]] = []

    class _TargetBHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen_b.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            return

    server_b = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TargetBHandler)
    thread_b = threading.Thread(target=server_b.serve_forever, daemon=True)
    thread_b.start()

    class _OriginAHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/cross":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{server_b.server_port}/landed")
                self.end_headers()
                return
            if self.path == "/same":
                self.send_response(302)
                self.send_header("Location", "/same-landed")
                self.end_headers()
                return
            seen_a_final.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            return

    server_a = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OriginAHandler)
    thread_a = threading.Thread(target=server_a.serve_forever, daemon=True)
    thread_a.start()

    try:
        opener = url_boundary.safe_http_opener(allow_private=True)

        cross_req = urllib.request.Request(
            f"http://127.0.0.1:{server_a.server_port}/cross",
            headers={
                "Authorization": "Bearer secret-auth",
                "Proxy-Authorization": "Basic secret-proxy",
                "Cookie": "sid=secret-cookie",
                "User-Agent": "RelayTV-Test/1.0",
            },
        )
        cross_req.add_unredirected_header("Cookie", "sid=unredirected-secret")
        with opener.open(cross_req, timeout=3) as resp:
            assert resp.read() == b"ok"

        assert len(seen_b) == 1
        assert "authorization" not in seen_b[0]
        assert "proxy-authorization" not in seen_b[0]
        assert "cookie" not in seen_b[0]
        assert seen_b[0].get("user-agent") == "RelayTV-Test/1.0"

        same_req = urllib.request.Request(
            f"http://127.0.0.1:{server_a.server_port}/same",
            headers={
                "Authorization": "Bearer keep-same-origin",
                "Cookie": "sid=keep-cookie",
            },
        )
        with opener.open(same_req, timeout=3) as resp:
            assert resp.read() == b"ok"

        assert len(seen_a_final) == 1
        assert seen_a_final[0].get("authorization") == "Bearer keep-same-origin"
        assert seen_a_final[0].get("cookie") == "sid=keep-cookie"
    finally:
        server_a.shutdown()
        server_a.server_close()
        server_b.shutdown()
        server_b.server_close()
        thread_a.join(timeout=2)
        thread_b.join(timeout=2)
