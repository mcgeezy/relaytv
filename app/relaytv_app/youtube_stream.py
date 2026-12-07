# SPDX-License-Identifier: GPL-3.0-only
"""Seekable, bounded-range transport for resolved YouTube media.

Some googlevideo servers throttle open-ended requests below the media bitrate.
The FFmpeg shipped in our image cannot split those requests itself. Keep the
original signed URL in playback state; only hand mpv a process-local capability.
No download workers or files survive a request.
"""

from collections import OrderedDict
from dataclasses import dataclass, field, replace
import http.client
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urljoin, urlsplit

from . import config, url_boundary

_ORIG_URLOPEN = urllib.request.urlopen


CHUNK_BYTES = 1024 * 1024
MAX_SOURCES = 128
SOURCE_TTL = 6 * 60 * 60
MAX_REDIRECTS = 3
_ALLOWED_MEDIA_TYPES = frozenset(("audio/webm", "audio/mp4", "video/webm", "video/mp4"))
_ALLOWED_REDIRECT_CODES = frozenset((301, 302, 303, 307, 308))
_STALE_EDGE_HTTP_CODES = frozenset((403, 404, 410))


@dataclass(frozen=True)
class StreamSource:
    url: str = field(repr=False)
    size: int
    media_type: str
    expires_at: float
    edge_url: str = field(default="", repr=False)


_LOCK = threading.Lock()
_SOURCES: OrderedDict[str, StreamSource] = OrderedDict()


def _is_valid_googlevideo_playback_url(
    url: str | None,
    *,
    require_sizing_params: bool = False,
    expected_size: int | None = None,
) -> bool:
    """Return True for valid HTTPS *.googlevideo.com/videoplayback URLs."""
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (ValueError, TypeError):
        return False
    hostname = (parsed.hostname or "").lower().rstrip(".")
    suffix = ".googlevideo.com"
    if (
        parsed.scheme.lower() != "https"
        or hostname == "googlevideo.com"
        or not hostname.endswith(suffix)
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != "/videoplayback"
    ):
        return False
    prefix = hostname[: -len(suffix)]
    if not prefix or prefix.startswith(".") or prefix.endswith(".") or ".." in prefix:
        return False
    query = parse_qs(parsed.query)
    clen_vals = query.get("clen", [])
    if require_sizing_params:
        mime_vals = query.get("mime", [])
        if (
            len(mime_vals) != 1
            or mime_vals[0] not in _ALLOWED_MEDIA_TYPES
            or len(clen_vals) != 1
            or not clen_vals[0].isdecimal()
            or not 0 < int(clen_vals[0]) <= 2**40
        ):
            return False
    if expected_size is not None and clen_vals:
        if (
            len(clen_vals) != 1
            or not clen_vals[0].isdecimal()
            or int(clen_vals[0]) != expected_size
        ):
            return False
    return True


def proxy_url(url: str | None) -> str | None:
    """Wrap finite YouTube media only; leave all other transports untouched."""
    if not _is_valid_googlevideo_playback_url(url, require_sizing_params=True):
        return url
    assert isinstance(url, str)
    query = parse_qs(urlsplit(url).query)
    (media_type,) = query["mime"]
    (length,) = query["clen"]
    now = time.monotonic()
    with _LOCK:
        for token, source in list(_SOURCES.items()):
            if source.expires_at <= now:
                del _SOURCES[token]
        for token, source in list(_SOURCES.items()):
            if source.url == url:
                _SOURCES.move_to_end(token)
                break
        else:
            token = secrets.token_urlsafe(24)
            _SOURCES[token] = StreamSource(url, int(length), media_type, now + SOURCE_TTL)
            while len(_SOURCES) > MAX_SOURCES:
                _SOURCES.popitem(last=False)
    return f"http://127.0.0.1:{config.server_port()}/youtube-stream/{token}"


def peek_proxy_url(source_url: str | None) -> str | None:
    """Return an existing non-expired proxy URL without mutating registry state."""
    if not source_url:
        return None
    now = time.monotonic()
    matched_token: str | None = None
    with _LOCK:
        for token, source in _SOURCES.items():
            if source.url == source_url and source.expires_at > now:
                matched_token = token
                break
    if matched_token is None:
        return None
    return f"http://127.0.0.1:{config.server_port()}/youtube-stream/{matched_token}"


def get_source(token: str) -> StreamSource | None:
    with _LOCK:
        source = _SOURCES.get(token)
        if source is not None and source.expires_at <= time.monotonic():
            del _SOURCES[token]
            return None
        return source


def byte_range(header: str | None, size: int) -> tuple[int, int]:
    """Resolve one HTTP byte range, including suffix and open-ended seeks."""
    if header is None:
        return 0, size - 1
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not match or not any(match.groups()):
        raise ValueError("invalid byte range")
    first, last = match.groups()
    if not first:
        suffix = int(last)
        if suffix <= 0:
            raise ValueError("invalid suffix range")
        return max(0, size - suffix), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or end < start:
        raise ValueError("unsatisfiable byte range")
    return start, end


class StreamProxyError(Exception):
    """Public-safe failure: never include the signed source URL."""


class _StaleEdgeError(StreamProxyError):
    """Internal marker for edge failures eligible for one fallback to source.url."""


class _GooglevideoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow bounded HTTPS redirects strictly within *.googlevideo.com/videoplayback."""

    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code not in _ALLOWED_REDIRECT_CODES or req.get_method() not in ("GET", "HEAD"):
            return None
        hops = int(getattr(req, "_relaytv_redirect_hops", 0)) + 1
        if hops > MAX_REDIRECTS:
            return None
        resolved = urljoin(req.full_url, str(newurl or ""))
        expected_size = getattr(req, "_relaytv_expected_size", None)
        if not _is_valid_googlevideo_playback_url(
            resolved, expected_size=expected_size
        ) or not url_boundary.is_allowed_outbound_http_url(resolved, allow_private=False):
            return None
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is None:
            return None
        setattr(new_req, "_relaytv_redirect_hops", hops)
        if expected_size is not None:
            setattr(new_req, "_relaytv_expected_size", expected_size)
        return new_req


# Real *.googlevideo.com origins, redirects, and cached edge URLs always use
# _PUBLIC_OPENER (allow_private=False at TCP connect time). _OPENER remains
# for tests that swap a registered source URL to a local 127.0.0.1 server.
_PUBLIC_OPENER = url_boundary.safe_http_opener(
    _GooglevideoRedirectHandler(), allow_private=False
)
_OPENER = url_boundary.safe_http_opener(
    _GooglevideoRedirectHandler(), allow_private=True
)


def _open_upstream(request: urllib.request.Request, *, timeout: float):
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    if _is_valid_googlevideo_playback_url(request.full_url):
        return _PUBLIC_OPENER.open(request, timeout=timeout)
    return _OPENER.open(request, timeout=timeout)


def _effective_source_url(source: StreamSource) -> str:
    with _LOCK:
        for cur in _SOURCES.values():
            if cur.url == source.url and cur.edge_url:
                return cur.edge_url
    return source.edge_url or source.url


def _remember_edge_url(source_url: str, edge_url: str) -> None:
    with _LOCK:
        for token, cur in list(_SOURCES.items()):
            if cur.url == source_url and cur.edge_url != edge_url:
                _SOURCES[token] = replace(cur, edge_url=edge_url)


def _fetch_chunk_from_url(
    source: StreamSource, target_url: str, start: int, end: int
) -> tuple[bytes, str]:
    request = urllib.request.Request(
        target_url,
        headers={
            "Range": f"bytes={start}-{end}",
            "Accept-Encoding": "identity",
        },
    )
    setattr(request, "_relaytv_expected_size", source.size)
    try:
        with _open_upstream(request, timeout=10) as response:
            if (
                response.status != 206
                or response.headers.get("Content-Range") != f"bytes {start}-{end}/{source.size}"
                or response.headers.get("Content-Encoding", "identity") != "identity"
            ):
                raise StreamProxyError("invalid upstream media range")
            data = response.read(end - start + 2)
            if len(data) != end - start + 1:
                raise StreamProxyError("incomplete upstream media range")
            final_url = getattr(response, "url", "")
            resolved_url = target_url
            if (
                isinstance(final_url, str)
                and final_url
                and final_url != target_url
                and _is_valid_googlevideo_playback_url(
                    final_url, expected_size=source.size
                )
            ):
                _remember_edge_url(source.url, final_url)
                resolved_url = final_url
            return data, resolved_url
    except StreamProxyError:
        raise
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        exc.close()
        if code in _STALE_EDGE_HTTP_CODES:
            raise _StaleEdgeError("upstream media download failed") from None
        raise StreamProxyError("upstream media download failed") from None
    except TimeoutError:
        raise StreamProxyError("upstream media download failed") from None
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            raise StreamProxyError("upstream media download failed") from None
        raise _StaleEdgeError("upstream media download failed") from None
    except (OSError, http.client.HTTPException):
        raise _StaleEdgeError("upstream media download failed") from None
    except ValueError:
        raise StreamProxyError("upstream media download failed") from None


def _fetch_chunk_with_url(
    source: StreamSource, start: int, end: int
) -> tuple[bytes, str]:
    end = min(end, start + CHUNK_BYTES - 1)
    target_url = _effective_source_url(source)
    try:
        return _fetch_chunk_from_url(source, target_url, start, end)
    except _StaleEdgeError:
        if target_url != source.url:
            _remember_edge_url(source.url, "")
            return _fetch_chunk_from_url(source, source.url, start, end)
        raise


def fetch_chunk(source: StreamSource, start: int, end: int) -> bytes:
    """Fetch and validate one bounded response before exposing its bytes."""
    return _fetch_chunk_with_url(source, start, end)[0]


def iter_stream(source: StreamSource, start: int, end: int, first: bytes):
    current_url = _effective_source_url(source)
    active_source = (
        replace(source, edge_url=current_url)
        if current_url != source.url
        else source
    )

    def _gen():
        nonlocal active_source, start
        yield first
        start += len(first)
        while start <= end:
            data, resolved_url = _fetch_chunk_with_url(active_source, start, end)
            if (
                resolved_url
                and resolved_url != active_source.url
                and _is_valid_googlevideo_playback_url(
                    resolved_url, expected_size=active_source.size
                )
            ):
                if active_source.edge_url != resolved_url:
                    active_source = replace(active_source, edge_url=resolved_url)
            elif resolved_url == active_source.url and active_source.edge_url:
                active_source = replace(active_source, edge_url="")
            yield data
            start += len(data)

    return _gen()
