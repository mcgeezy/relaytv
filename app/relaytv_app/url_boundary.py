# SPDX-License-Identifier: GPL-3.0-only
"""One parser for the hostname/port boundary.

Three places asked the same question about a URL and answered it three ways:
input validation (``resolver.validate_user_url``), public serialization
(``public_media.sanitize_public_url``), and provider classification
(``resolver.provider_from_url``). Two defects lived in the gap.

The first is that ``urlsplit`` does not validate a port. It accepts
``http://host:99999/a`` and ``http://host:abc/a`` happily; it is the ``.port``
accessor that raises ``ValueError``. Validation never touched ``.port``, so
those URLs were accepted at ingestion and blew up later in serialization —
turning one poisoned queue item into a permanent failure of ``/queue``,
``/status``, ``/history``, and every realtime snapshot, which survived a
restart because the value was on disk.

The second is that provider classification matched hosts by substring, so
``evil-youtu.com`` classified as YouTube and ``rumble.com.evil.net`` as Rumble.
``str.endswith`` alone is not enough either: ``"evilrumble.com".endswith(
"rumble.com")`` is True. Matching needs an explicit dot boundary.

Parsing here never raises. Callers decide what a malformed URL means: input
validation rejects it, serialization omits it, classification calls it
``other``.
"""

from collections import OrderedDict, deque
from dataclasses import dataclass
import http.client
import ipaddress
import re
import select
import socket
import threading
import time
from typing import Callable
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit


@dataclass(frozen=True)
class ParsedUrl:
    """The parts of a URL the app actually makes decisions on."""

    scheme: str
    hostname: str
    port: int | None
    # The netloc exactly as it appeared. Distinguishes "no authority at all"
    # (a relative reference, or file:///path) from "an authority that has no
    # usable hostname" (http://:80/a) — different inputs that callers treat
    # differently, and which a rebuilt netloc collapses together.
    raw_netloc: str
    path: str
    query: str
    fragment: str
    username: str
    password: str

    @property
    def netloc(self) -> str:
        """Rebuild the netloc from validated parts, dropping credentials.

        IPv6 literals are re-bracketed; ``hostname`` strips the brackets that
        make the address parseable.
        """
        if not self.hostname:
            return ""
        host = f"[{self.hostname}]" if ":" in self.hostname else self.hostname
        if self.port is not None:
            return f"{host}:{self.port}"
        return host


def parse_url(value: object) -> ParsedUrl | None:
    """Parse a URL into canonical parts, or ``None`` when it is malformed.

    ``None`` means the value cannot be reasoned about: an unparseable netloc,
    or a port that is not an integer in 0-65535. It does *not* mean the URL is
    relative — a relative reference parses fine with an empty scheme and host,
    which is how upload paths like ``/media/uploads/...`` stay usable.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
    except Exception:
        return None
    raw_netloc = parts.netloc or ""
    if "\\" in raw_netloc:
        return None
    try:
        # The accessor that validates. Both of these raise ValueError:
        # a non-numeric port, and one outside 0-65535.
        port = parts.port
        hostname = parts.hostname or ""
        username = parts.username or ""
        password = parts.password or ""
    except ValueError:
        return None
    return ParsedUrl(
        scheme=(parts.scheme or "").lower(),
        hostname=hostname.lower().rstrip("."),
        port=port,
        raw_netloc=raw_netloc,
        path=parts.path or "",
        query=parts.query or "",
        fragment=parts.fragment or "",
        username=username,
        password=password,
    )


def host_matches(host: str, domain: str) -> bool:
    """Return True when ``host`` is ``domain`` or a subdomain of it.

    The dot boundary is the whole point: a bare ``endswith`` matches
    ``evilrumble.com`` against ``rumble.com``, and a substring test matches
    ``rumble.com.evil.net``.
    """
    left = str(host or "").strip().lower().rstrip(".")
    right = str(domain or "").strip().lower().rstrip(".")
    if not left or not right:
        return False
    return left == right or left.endswith("." + right)


def host_matches_any(host: str, domains: tuple[str, ...]) -> bool:
    """Return True when ``host`` matches any of ``domains`` at a dot boundary."""
    return any(host_matches(host, domain) for domain in domains)


_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_IPV4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_IPV4_LIMITED_BROADCAST = ipaddress.IPv4Address("255.255.255.255")
_SENSITIVE_REDIRECT_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie"}
)
_NON_CANONICAL_NUMERIC_HOST = re.compile(
    r"^(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*$"
)
_RFC2606_TEST_DOMAINS = (
    "example",
    "example.com",
    "example.net",
    "example.org",
    "invalid",
    "test",
)
_ORIG_URLOPEN = urllib.request.urlopen

POOL_IDLE_TTL_SEC = 30.0
POOL_MAX_IDLE_PER_KEY = 4
POOL_MAX_KEYS = 32
_DEFAULT_HTTPS_CTX_LOCK = threading.Lock()
_DEFAULT_HTTPS_CTX = None


def _default_https_context():
    global _DEFAULT_HTTPS_CTX
    with _DEFAULT_HTTPS_CTX_LOCK:
        if _DEFAULT_HTTPS_CTX is None:
            http_version = http.client.HTTPSConnection._http_vsn
            _DEFAULT_HTTPS_CTX = http.client._create_https_context(http_version)
        return _DEFAULT_HTTPS_CTX


def _is_forbidden_ip_obj(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool = True,
    allow_loopback: bool = True,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        embedded: list[ipaddress.IPv4Address] = []
        if ip.ipv4_mapped is not None:
            embedded.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            embedded.append(ip.sixtofour)
        if ip.teredo is not None:
            embedded.extend(ip.teredo)
        if ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL or ip in _IPV4_TRANSLATED:
            embedded.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if int(ip) <= 0xFFFFFFFF and not ip.is_loopback and not ip.is_unspecified:
            # Deprecated IPv4-compatible IPv6 literal such as [::169.254.169.254].
            embedded.append(ipaddress.IPv4Address(int(ip)))
        if any(
            _is_forbidden_ip_obj(
                v4, allow_private=allow_private, allow_loopback=allow_loopback
            )
            for v4 in embedded
        ):
            return True
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and (
        ip.packed[0] == 0 or ip == _IPV4_LIMITED_BROADCAST
    ):
        return True
    if not allow_loopback and ip.is_loopback:
        return True
    if not allow_private:
        if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
            return True
        if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_reserved:
            return True
    return False


def is_forbidden_ip_literal(
    hostname: object,
    *,
    allow_private: bool = True,
    allow_loopback: bool = True,
) -> bool:
    """Return True when ``hostname`` is a forbidden or non-canonical IP literal.

    When ``allow_private`` is True (default), private RFC1918 LAN addresses and
    loopback are permitted so local media servers (Jellyfin/Emby/Plex, IPTV
    proxies, NAS shares, and same-host relays) continue working while cloud
    metadata / link-local (169.254.0.0/16, fe80::/10), unspecified
    (0.0.0.0/8, ::), broadcast, multicast, NAT64/SIIT/6to4/Teredo/IPv4-compatible
    wrappers, and non-canonical BSD ``inet_aton`` IPv4 forms (hex, octal,
    integer, shorthand) are rejected. When ``allow_loopback`` is False,
    loopback addresses (127.0.0.0/8, ::1, and IPv6-embedded loopback) are
    rejected even when private LAN addresses are allowed. When ``allow_private``
    is False, private, loopback, CGNAT, reserved, and non-global addresses are
    also rejected.
    """
    raw = str(hostname or "").strip().lower().rstrip(".")
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if not raw:
        return False
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        if _NON_CANONICAL_NUMERIC_HOST.fullmatch(raw):
            return True
        try:
            socket.inet_aton(raw)
        except OSError:
            return False
        return True
    return _is_forbidden_ip_obj(
        ip, allow_private=allow_private, allow_loopback=allow_loopback
    )


def has_forbidden_resolved_address(
    hostname: object,
    *,
    allow_private: bool = True,
    allow_loopback: bool = True,
) -> bool:
    """Return True when ``hostname`` is or resolves in DNS to a forbidden IP."""
    raw = str(hostname or "").strip().lower().rstrip(".")
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if not raw:
        return False
    if is_forbidden_ip_literal(
        raw, allow_private=allow_private, allow_loopback=allow_loopback
    ):
        return True
    addr_candidate = raw.split("%", 1)[0]
    try:
        ipaddress.ip_address(addr_candidate)
        return False
    except ValueError:
        pass
    if host_matches_any(raw, _RFC2606_TEST_DOMAINS):
        return False
    try:
        infos = socket.getaddrinfo(raw, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for _family, _socktype, _proto, _canon, sockaddr in infos:
        if not sockaddr:
            continue
        if is_forbidden_ip_literal(
            sockaddr[0], allow_private=allow_private, allow_loopback=allow_loopback
        ):
            return True
    return False


def is_syntactically_allowed_outbound_http_url(
    value: object,
    *,
    allow_private: bool = True,
    allow_loopback: bool = True,
) -> bool:
    """Return True when ``value`` has a permitted http(s) scheme, host, and IP literal (no DNS)."""
    parsed = parse_url(value)
    if parsed is None or parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if is_forbidden_ip_literal(
        parsed.hostname, allow_private=allow_private, allow_loopback=allow_loopback
    ):
        return False
    return True


def is_allowed_outbound_http_url(
    value: object,
    *,
    allow_private: bool = True,
    allow_loopback: bool = True,
) -> bool:
    """Return True when ``value`` is an http(s) URL with a permitted host and DNS target."""
    if not is_syntactically_allowed_outbound_http_url(
        value, allow_private=allow_private, allow_loopback=allow_loopback
    ):
        return False
    parsed = parse_url(value)
    if parsed is None or has_forbidden_resolved_address(
        parsed.hostname, allow_private=allow_private, allow_loopback=allow_loopback
    ):
        return False
    return True


def _http_origin_key(value: object) -> tuple[str, str, int] | None:
    parsed = parse_url(value)
    if parsed is None or parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    return (
        parsed.scheme,
        parsed.hostname,
        int(parsed.port if parsed.port is not None else default_port),
    )


def strip_cross_origin_redirect_headers(
    source_url: object,
    target_url: object,
    redirected_req: urllib.request.Request | None,
) -> urllib.request.Request | None:
    """Drop ambient auth/cookie headers when an HTTP redirect crosses origins."""
    if redirected_req is None:
        return None
    src_origin = _http_origin_key(source_url)
    dst_origin = _http_origin_key(target_url)
    if src_origin is not None and dst_origin is not None and src_origin == dst_origin:
        return redirected_req
    for hdr_map in (redirected_req.headers, redirected_req.unredirected_hdrs):
        for key in [k for k in hdr_map if str(k).lower() in _SENSITIVE_REDIRECT_HEADERS]:
            hdr_map.pop(key, None)
    return redirected_req


class SafeHttpRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP redirects to non-http(s) schemes or forbidden IP/DNS targets."""

    def __init__(
        self, *, allow_private: bool = True, allow_loopback: bool = True
    ) -> None:
        super().__init__()
        self._allow_private = bool(allow_private)
        self._allow_loopback = bool(allow_loopback)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, str(newurl or ""))
        if not is_allowed_outbound_http_url(
            resolved,
            allow_private=self._allow_private,
            allow_loopback=self._allow_loopback,
        ):
            raise urllib.error.URLError("Blocked unsafe redirect target")
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        return strip_cross_origin_redirect_headers(req.full_url, resolved, redirected)


def _safe_create_connection(
    address,
    timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address=None,
    *,
    allow_private: bool = True,
    allow_loopback: bool = True,
):
    """Validate and connect the same DNS answers, without a second lookup."""
    host, port = address
    if is_forbidden_ip_literal(
        host, allow_private=allow_private, allow_loopback=allow_loopback
    ):
        raise OSError("Blocked unsafe connection target")
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not infos or any(
        is_forbidden_ip_literal(
            info[4][0], allow_private=allow_private, allow_loopback=allow_loopback
        )
        for info in infos
    ):
        raise OSError("Blocked unsafe connection target")
    last_error = None
    for family, socktype, proto, _canon, sockaddr in infos:
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            if sock is not None:
                sock.close()
    raise last_error or OSError("No usable connection target")


def _close_connection_quietly(conn: http.client.HTTPConnection | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


def _socket_is_stale(sock) -> bool:
    if sock is None or getattr(sock, "_closed", False):
        return True
    try:
        fd = sock.fileno()
    except (OSError, ValueError, AttributeError):
        return True
    if not isinstance(fd, int):
        return False
    if fd < 0:
        return True
    pending = getattr(sock, "pending", None)
    if callable(pending):
        try:
            if pending() > 0:
                return True
        except OSError:
            return True
    try:
        readable, _writable, exceptional = select.select([sock], [], [sock], 0.0)
        if readable or exceptional:
            return True
    except (OSError, ValueError):
        return True
    return False


_PoolKey = tuple[str, str, int, bool, bool, int]


class _OutboundConnectionPool:
    """Thread-safe, bounded idle keep-alive connection pool keyed by origin & policy."""

    def __init__(
        self,
        *,
        idle_ttl_sec: float = POOL_IDLE_TTL_SEC,
        max_idle_per_key: int = POOL_MAX_IDLE_PER_KEY,
        max_keys: int = POOL_MAX_KEYS,
    ) -> None:
        self._idle_ttl_sec = float(idle_ttl_sec)
        self._max_idle_per_key = max(1, int(max_idle_per_key))
        self._max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._buckets: OrderedDict[
            _PoolKey, deque[tuple[http.client.HTTPConnection, float, object]]
        ] = OrderedDict()

    def acquire(
        self,
        key: _PoolKey,
        *,
        timeout,
        ssl_context: object,
    ) -> http.client.HTTPConnection | None:
        now = time.monotonic()
        stale: list[http.client.HTTPConnection] = []
        chosen: http.client.HTTPConnection | None = None
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket:
                self._buckets.move_to_end(key)
                while bucket:
                    conn, returned_at, saved_ctx = bucket.pop()
                    if (
                        (now - returned_at) > self._idle_ttl_sec
                        or saved_ctx is not ssl_context
                        or conn.sock is None
                        or _socket_is_stale(conn.sock)
                    ):
                        stale.append(conn)
                        continue
                    try:
                        effective_timeout = (
                            socket.getdefaulttimeout()
                            if timeout is socket._GLOBAL_DEFAULT_TIMEOUT
                            else timeout
                        )
                        conn.sock.settimeout(effective_timeout)
                        conn.timeout = timeout
                    except OSError:
                        stale.append(conn)
                        continue
                    chosen = conn
                    break
                if not bucket:
                    self._buckets.pop(key, None)
        for conn in stale:
            _close_connection_quietly(conn)
        return chosen

    def release(
        self,
        key: _PoolKey,
        conn: http.client.HTTPConnection | None,
        *,
        ssl_context: object,
    ) -> None:
        if conn is None or conn.sock is None or getattr(conn.sock, "_closed", False):
            _close_connection_quietly(conn)
            return
        evicted: list[http.client.HTTPConnection] = []
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._buckets[key] = bucket
            else:
                self._buckets.move_to_end(key)
            bucket.append((conn, time.monotonic(), ssl_context))
            while len(bucket) > self._max_idle_per_key:
                old_conn, _ts, _ctx = bucket.popleft()
                evicted.append(old_conn)
            while len(self._buckets) > self._max_keys:
                _old_key, old_bucket = self._buckets.popitem(last=False)
                while old_bucket:
                    old_conn, _ts, _ctx = old_bucket.popleft()
                    evicted.append(old_conn)
        for old_conn in evicted:
            _close_connection_quietly(old_conn)

    def clear(self) -> None:
        evicted: list[http.client.HTTPConnection] = []
        with self._lock:
            while self._buckets:
                _key, bucket = self._buckets.popitem(last=False)
                while bucket:
                    conn, _ts, _ctx = bucket.popleft()
                    evicted.append(conn)
        for conn in evicted:
            _close_connection_quietly(conn)


_CONNECTION_POOL = _OutboundConnectionPool()


def clear_connection_pool() -> None:
    """Close and discard all idle outbound keep-alive connections."""
    _CONNECTION_POOL.clear()


class _PooledHTTPResponse(http.client.HTTPResponse):
    """HTTPResponse that returns clean keep-alive connections to the pool."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._pool_release_cb: Callable[[bool], None] | None = None
        self._released = False
        self._closing_abruptly = False
        self._had_read_error = False
        self._chunked_clean_eof = False

    def _release_to_pool(self, *, reusable: bool) -> None:
        if self._released:
            return
        self._released = True
        cb = self._pool_release_cb
        self._pool_release_cb = None
        if cb is not None:
            cb(bool(reusable))

    def read(self, amt=None):
        try:
            return super().read(amt)
        except Exception:
            self._had_read_error = True
            raise

    def read1(self, n=-1):
        try:
            return super().read1(n)
        except Exception:
            self._had_read_error = True
            raise

    def readinto(self, b):
        try:
            return super().readinto(b)
        except Exception:
            self._had_read_error = True
            raise

    def readline(self, limit=-1):
        try:
            return super().readline(limit)
        except Exception:
            self._had_read_error = True
            raise

    def _read_next_chunk_size(self):
        try:
            return super()._read_next_chunk_size()
        except Exception:
            self._had_read_error = True
            raise

    def _read_and_discard_trailer(self):
        try:
            result = super()._read_and_discard_trailer()
        except Exception:
            self._had_read_error = True
            raise
        self._chunked_clean_eof = True
        return result

    def close(self) -> None:
        if self.fp is not None and not (
            self._method == "HEAD" or (not self.chunked and self.length == 0)
        ):
            self._closing_abruptly = True
        try:
            super().close()
        finally:
            self._release_to_pool(reusable=False)

    def _close_conn(self) -> None:
        reusable = (
            not self.will_close
            and not self._closing_abruptly
            and not self._had_read_error
            and (
                self._method == "HEAD"
                or (not self.chunked and self.length == 0)
                or (bool(self.chunked) and self._chunked_clean_eof)
            )
        )
        try:
            super()._close_conn()
        finally:
            self._release_to_pool(reusable=reusable)


class _SafeHTTPConnection(http.client.HTTPConnection):
    response_class = _PooledHTTPResponse

    def __init__(
        self,
        *args,
        allow_private: bool = True,
        allow_loopback: bool = True,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._allow_private = bool(allow_private)
        self._allow_loopback = bool(allow_loopback)
        if self._allow_private and self._allow_loopback:
            self._create_connection = (
                lambda address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None: (
                    _safe_create_connection(address, timeout, source_address)
                )
            )
        else:
            self._create_connection = (
                lambda address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None: (
                    _safe_create_connection(
                        address,
                        timeout,
                        source_address,
                        allow_private=self._allow_private,
                        allow_loopback=self._allow_loopback,
                    )
                )
            )


class _SafeHTTPSConnection(http.client.HTTPSConnection):
    response_class = _PooledHTTPResponse

    def __init__(
        self,
        *args,
        allow_private: bool = True,
        allow_loopback: bool = True,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._allow_private = bool(allow_private)
        self._allow_loopback = bool(allow_loopback)
        # Keep the original host for TLS SNI and certificate verification.
        if self._allow_private and self._allow_loopback:
            self._create_connection = (
                lambda address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None: (
                    _safe_create_connection(address, timeout, source_address)
                )
            )
        else:
            self._create_connection = (
                lambda address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None: (
                    _safe_create_connection(
                        address,
                        timeout,
                        source_address,
                        allow_private=self._allow_private,
                        allow_loopback=self._allow_loopback,
                    )
                )
            )


_IDEMPOTENT_HTTP_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})


class _SafeKeepAliveMixin:
    """Keep-alive opener mixin preserving SSRF connect checks and retry on stale idle sockets."""

    def do_open(self, http_class, req, **http_conn_args):
        host = req.host
        if not host:
            raise urllib.error.URLError("no host given")

        allow_private = bool(
            http_conn_args.pop("allow_private", getattr(self, "_allow_private", True))
        )
        allow_loopback = bool(
            http_conn_args.pop("allow_loopback", getattr(self, "_allow_loopback", True))
        )
        ssl_context = http_conn_args.get("context")
        scheme = "https" if issubclass(http_class, http.client.HTTPSConnection) else "http"
        parsed = parse_url(f"{scheme}://{host}")
        if parsed is None or not parsed.hostname:
            raise urllib.error.URLError("no host given")
        port = (
            parsed.port
            if parsed.port is not None
            else (443 if scheme == "https" else 80)
        )
        pool_key: _PoolKey = (
            scheme,
            parsed.hostname,
            port,
            allow_private,
            allow_loopback,
            id(ssl_context) if ssl_context is not None else 0,
        )

        headers = dict(req.unredirected_hdrs)
        headers.update({k: v for k, v in req.headers.items() if k not in headers})
        has_explicit_close = any(
            str(k).lower() == "connection" and "close" in str(v).lower()
            for k, v in headers.items()
        )
        if not any(str(k).lower() == "connection" for k in headers):
            headers["Connection"] = "keep-alive"
        headers = {name.title(): val for name, val in headers.items()}

        can_pool = not bool(req._tunnel_host)
        can_retry_body = req.data is None or isinstance(
            req.data, (bytes, bytearray, memoryview)
        )
        is_idempotent = (
            str(req.get_method() or "GET").strip().upper()
            in _IDEMPOTENT_HTTP_METHODS
        )
        encode_chunked = req.has_header("Transfer-encoding")

        resp = None
        conn: http.client.HTTPConnection | None = None
        for attempt in range(2):
            reused = False
            if can_pool and attempt == 0:
                conn = _CONNECTION_POOL.acquire(
                    pool_key,
                    timeout=req.timeout,
                    ssl_context=ssl_context,
                )
                reused = conn is not None

            if conn is None:
                conn_kwargs = dict(http_conn_args)
                if issubclass(http_class, (_SafeHTTPConnection, _SafeHTTPSConnection)):
                    conn_kwargs["allow_private"] = allow_private
                    conn_kwargs["allow_loopback"] = allow_loopback
                conn = http_class(host, timeout=req.timeout, **conn_kwargs)
                conn.set_debuglevel(self._debuglevel)
                if req._tunnel_host:
                    tunnel_headers = {}
                    proxy_auth_hdr = "Proxy-Authorization"
                    if proxy_auth_hdr in headers:
                        tunnel_headers[proxy_auth_hdr] = headers[proxy_auth_hdr]
                        del headers[proxy_auth_hdr]
                    conn.set_tunnel(req._tunnel_host, headers=tunnel_headers)

            can_retry = reused and can_retry_body and is_idempotent and attempt == 0
            try:
                try:
                    conn.request(
                        req.get_method(),
                        req.selector,
                        req.data,
                        headers,
                        encode_chunked=encode_chunked,
                    )
                except OSError as err:
                    _close_connection_quietly(conn)
                    if can_retry and not isinstance(err, (TimeoutError, socket.timeout)):
                        conn = None
                        continue
                    raise urllib.error.URLError(err) from err
                try:
                    resp = conn.getresponse()
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    ConnectionResetError,
                    BrokenPipeError,
                ):
                    _close_connection_quietly(conn)
                    if can_retry:
                        conn = None
                        continue
                    raise
                except OSError as err:
                    _close_connection_quietly(conn)
                    if can_retry and not isinstance(err, (TimeoutError, socket.timeout)):
                        conn = None
                        continue
                    raise
                break
            except Exception:
                _close_connection_quietly(conn)
                raise

        assert conn is not None and resp is not None
        if (
            not can_pool
            or has_explicit_close
            or resp.will_close
            or not (200 <= resp.status < 400)
            or not isinstance(resp, _PooledHTTPResponse)
        ):
            if conn.sock:
                try:
                    conn.sock.close()
                except Exception:
                    pass
                conn.sock = None
        else:
            def _release_cb(
                reusable: bool,
                _conn=conn,
                _key=pool_key,
                _ctx=ssl_context,
            ) -> None:
                if reusable:
                    _CONNECTION_POOL.release(_key, _conn, ssl_context=_ctx)
                else:
                    _close_connection_quietly(_conn)

            resp._pool_release_cb = _release_cb

        resp.url = req.get_full_url()
        resp.msg = resp.reason
        return resp


class SafeKeepAliveHTTPHandler(_SafeKeepAliveMixin, urllib.request.HTTPHandler):
    def __init__(
        self,
        debuglevel: int = 0,
        *,
        allow_private: bool = True,
        allow_loopback: bool = True,
    ) -> None:
        super().__init__(debuglevel=debuglevel)
        self._allow_private = bool(allow_private)
        self._allow_loopback = bool(allow_loopback)

    def http_open(self, req):
        return self.do_open(
            _SafeHTTPConnection,
            req,
            allow_private=self._allow_private,
            allow_loopback=self._allow_loopback,
        )


class SafeKeepAliveHTTPSHandler(_SafeKeepAliveMixin, urllib.request.HTTPSHandler):
    def __init__(
        self,
        debuglevel: int | None = None,
        context=None,
        check_hostname=None,
        *,
        allow_private: bool = True,
        allow_loopback: bool = True,
    ) -> None:
        if context is None and check_hostname is None:
            context = _default_https_context()
        super().__init__(
            debuglevel=debuglevel,
            context=context,
            check_hostname=check_hostname,
        )
        self._allow_private = bool(allow_private)
        self._allow_loopback = bool(allow_loopback)

    def https_open(self, req):
        return self.do_open(
            _SafeHTTPSConnection,
            req,
            context=self._context,
            allow_private=self._allow_private,
            allow_loopback=self._allow_loopback,
        )


_SafeHTTPHandler = SafeKeepAliveHTTPHandler
_SafeHTTPSHandler = SafeKeepAliveHTTPSHandler


def safe_http_opener(
    *redirect_handlers,
    allow_private: bool = True,
    allow_loopback: bool = True,
):
    """Build a direct opener that checks the actual socket addresses on every hop.

    Ambient proxies cannot enforce this boundary: they resolve the destination
    themselves, outside our connection validation.
    """
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        SafeKeepAliveHTTPHandler(
            allow_private=allow_private, allow_loopback=allow_loopback
        ),
        SafeKeepAliveHTTPSHandler(
            allow_private=allow_private, allow_loopback=allow_loopback
        ),
        *(
            redirect_handlers
            or (
                SafeHttpRedirectHandler(
                    allow_private=allow_private, allow_loopback=allow_loopback
                ),
            )
        ),
    )


_DEFAULT_SAFE_OPENER = safe_http_opener(allow_private=True)
_DEFAULT_PUBLIC_SAFE_OPENER = safe_http_opener(allow_private=False)


def safe_urlopen(
    url_or_req, *, timeout: float = 15.0, allow_private: bool = True
):
    """Open an http(s) URL after validating its host, DNS resolution, and redirects."""
    raw_url = (
        url_or_req.full_url
        if isinstance(url_or_req, urllib.request.Request)
        else str(url_or_req or "")
    )
    if not is_syntactically_allowed_outbound_http_url(
        raw_url, allow_private=allow_private
    ):
        raise urllib.error.URLError("Blocked unsafe URL target")
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        if not is_allowed_outbound_http_url(raw_url, allow_private=allow_private):
            raise urllib.error.URLError("Blocked unsafe URL target")
        return urllib.request.urlopen(url_or_req, timeout=timeout)
    opener = _DEFAULT_SAFE_OPENER if allow_private else _DEFAULT_PUBLIC_SAFE_OPENER
    return opener.open(url_or_req, timeout=timeout)
