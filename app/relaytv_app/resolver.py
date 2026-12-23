# SPDX-License-Identifier: GPL-3.0-only
import ipaddress
import math
import os
import re
import shlex
import signal
import socket
import subprocess
import json
import tempfile
import time
import urllib.request
import shutil
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import env_int, has_usable_cookies_file, runtime_config
import platform
import threading
from urllib.parse import quote, urlencode, urlsplit

from fastapi import HTTPException

from .debug import debug_log, get_logger
from .thumb_cache import attach_local_thumbnail
from . import media_identity
from . import public_media
from . import upload_store
from . import url_boundary
from . import ytdlp_format_policy


logger = get_logger("resolver")


@dataclass(frozen=True)
class ResolvedStreams:
    """Playback source plus optional instructions for mpv's yt-dlp hook.

    Iteration deliberately yields only stream/audio so existing resolver
    callers can continue unpacking this result as a two-tuple.
    """

    stream: str
    audio: str | None = None
    transport: str = "direct"
    ytdl_format: str = ""
    ytdl_raw_options: str = ""
    live_status: str = ""
    available_at: float = 0.0
    # The winning strategy's base argv (program name + options, no format or
    # URL), so callers can re-run the exact strategy that produced this
    # result instead of re-deriving one that might lose.
    ytdlp_args: tuple[str, ...] = ()

    def __iter__(self):
        yield self.stream
        yield self.audio


_MPV_YTDL_RAW_BOOL_FLAGS = frozenset(
    {
        "force-ipv4",
        "force-ipv6",
        "no-playlist",
        "ignore-config",
    }
)


def _mpv_ytdl_raw_options(args: list[str]) -> str:
    """Translate the successful yt-dlp strategy into mpv hook options."""
    options: list[str] = []
    idx = 1 if args and not str(args[0]).startswith("-") else 0
    while idx < len(args):
        token = str(args[idx] or "").strip()
        idx += 1
        if token == "-4":
            key, value = "force-ipv4", ""
        elif token == "-6":
            key, value = "force-ipv6", ""
        elif not token.startswith("--"):
            continue
        else:
            key_value = token[2:]
            if "=" in key_value:
                key, value = key_value.split("=", 1)
            else:
                key = key_value
                value = ""
                if (
                    key not in _MPV_YTDL_RAW_BOOL_FLAGS
                    and idx < len(args)
                    and not str(args[idx]).startswith("-")
                ):
                    value = str(args[idx])
                    idx += 1
        if key in {"no-playlist", "ignore-config"}:
            continue
        # mpv's key/value-list parser splits pairs on commas and has no
        # backslash escaping (a `\,` makes option parsing fail outright);
        # length-prefixed quoting (%n%value) is the only way to carry a
        # comma, and a bare leading % would be read as a quote marker.
        if value and ("," in value or value.startswith("%")):
            value = f"%{len(value.encode('utf-8'))}%{value}"
        options.append(f"{key}={value}")
    return ",".join(options)


_SEGMENT_IPV4_CACHE_LOCK = threading.Lock()
_SEGMENT_IPV4_CACHE: OrderedDict[tuple[str, int], tuple[bool, float]] = OrderedDict()
_SEGMENT_IPV4_CACHE_TTL_SEC = 300.0
_SEGMENT_IPV4_CACHE_MAX = 64
_SEGMENT_IPV6_PROBE_TIMEOUT_SEC = 0.6
_SEGMENT_IPV4_PROBE_TIMEOUT_SEC = 1.0


def _args_specify_ip_family(args: list[str] | tuple[str, ...]) -> bool:
    for raw in args or ():
        tok = str(raw or "").strip()
        if tok in {"-4", "--force-ipv4", "-6", "--force-ipv6", "--source-address"}:
            return True
        if tok.startswith(("--force-ipv4=", "--force-ipv6=", "--source-address=")):
            return True
    return False


def _can_tcp_connect(addrinfo_entry: tuple, timeout_sec: float) -> bool:
    family, socktype, proto, _canon, sockaddr = addrinfo_entry
    try:
        with socket.socket(family, socktype, proto) as sock:
            sock.settimeout(timeout_sec)
            sock.connect(sockaddr)
        return True
    except OSError:
        return False


def _host_prefers_ipv4(host: str, port: int) -> bool:
    key = (host.lower(), int(port))
    now = time.monotonic()
    with _SEGMENT_IPV4_CACHE_LOCK:
        cached = _SEGMENT_IPV4_CACHE.get(key)
        if cached is not None and (now - cached[1]) < _SEGMENT_IPV4_CACHE_TTL_SEC:
            _SEGMENT_IPV4_CACHE.move_to_end(key)
            return cached[0]
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except OSError:
        return False
    v6_entry = None
    v4_entry = None
    for entry in infos:
        family = entry[0]
        sockaddr = entry[4]
        ip_text = str(sockaddr[0] if sockaddr else "")
        if not ip_text or url_boundary.is_forbidden_ip_literal(ip_text):
            return False
        if family == socket.AF_INET6 and v6_entry is None:
            v6_entry = entry
        elif family == socket.AF_INET and v4_entry is None:
            v4_entry = entry
    if v6_entry is None or v4_entry is None:
        with _SEGMENT_IPV4_CACHE_LOCK:
            _SEGMENT_IPV4_CACHE[key] = (False, time.monotonic())
            while len(_SEGMENT_IPV4_CACHE) > _SEGMENT_IPV4_CACHE_MAX:
                _SEGMENT_IPV4_CACHE.popitem(last=False)
        return False
    if _can_tcp_connect(v6_entry, _SEGMENT_IPV6_PROBE_TIMEOUT_SEC):
        with _SEGMENT_IPV4_CACHE_LOCK:
            _SEGMENT_IPV4_CACHE[key] = (False, time.monotonic())
            while len(_SEGMENT_IPV4_CACHE) > _SEGMENT_IPV4_CACHE_MAX:
                _SEGMENT_IPV4_CACHE.popitem(last=False)
        return False
    if _can_tcp_connect(v4_entry, _SEGMENT_IPV4_PROBE_TIMEOUT_SEC):
        logger.info("ytdlp_segment_host_ipv6_fallback host=%s", host)
        with _SEGMENT_IPV4_CACHE_LOCK:
            _SEGMENT_IPV4_CACHE[key] = (True, time.monotonic())
            while len(_SEGMENT_IPV4_CACHE) > _SEGMENT_IPV4_CACHE_MAX:
                _SEGMENT_IPV4_CACHE.popitem(last=False)
        return True
    return False


def _segment_host_prefers_ipv4(segment_urls: list[str]) -> bool:
    """Detect dual-stack segment CDN nodes whose IPv6 path is unreachable.

    YouTube control endpoints can answer quickly over IPv6 while a regional
    googlevideo edge blackholes IPv6 SYN packets, stalling yt-dlp's fragment
    probes past the playback-start watchdog unless IPv4 is selected.
    """
    seen: set[tuple[str, int]] = set()
    for raw_url in (segment_urls or [])[:2]:
        try:
            parsed = urlsplit(str(raw_url or "").strip())
            scheme = parsed.scheme.lower()
            if scheme not in {"https", "http"}:
                continue
            host = (parsed.hostname or "").strip().lower()
            if not host or url_boundary.is_forbidden_ip_literal(host):
                continue
            try:
                ipaddress.ip_address(host)
                continue
            except ValueError:
                pass
            port = parsed.port or (443 if scheme == "https" else 80)
        except Exception:
            continue
        target = (host, port)
        if target in seen:
            continue
        seen.add(target)
        if _host_prefers_ipv4(host, port):
            return True
    return False


class YouTubeBotCheckError(HTTPException):
    """YouTube refused resolution with an anti-bot challenge.

    Subclasses HTTPException (status 400) so route error handling is
    unchanged; queue advancement catches this type to skip the item instead
    of retrying, since a bot check will not clear on its own.
    """


class YouTubeUnavailableError(HTTPException):
    """YouTube explicitly rejected access to private, removed or members-only media."""


def _youtube_error_is_unavailable(error_text: str) -> bool:
    # Only classify an explicit extractor error reason. A generic "unavailable",
    # HTTP error or a title in a warning is not proof that retrying cannot help.
    for line in str(error_text or "").splitlines():
        match = re.match(r"ERROR:\s+(?:\[youtube\]\s+\S+:\s+)?(.+)", line.strip(), re.I)
        if not match:
            continue
        reason = match.group(1).lower()
        if reason.startswith(
            (
                "private video",
                "this video is private",
                "this video has been removed",
                "video has been removed",
                "this video is no longer available",
                "join this channel to get access to members-only content",
                "this video is available to this channel's members",
            )
        ):
            return True
    return False


class YouTubePostLiveProcessingError(HTTPException):
    """YouTube has ended the live stream but has not processed its replay.

    Raised only when yt-dlp fails with YouTube's own playability reason for
    an unready replay; an ended stream that still resolves keeps playing
    through mpv's yt-dlp hook like a live one.
    """

    def __init__(self, title: str) -> None:
        self.title = str(title or "").strip()
        super().__init__(status_code=409, detail="YouTube replay is still processing")


class YouTubeUpcomingError(HTTPException):
    """YouTube video has not premiered or gone live yet.

    Subclasses HTTPException (status 400) so route error handling remains
    backward compatible while carrying structured timing/reason details for
    on-screen toasts and client feedback.
    """

    def __init__(self, reason: str, url: str = "") -> None:
        self.reason = str(reason or "").strip()
        self.url = str(url or "").strip()
        detail = (
            f"yt-dlp failed: YouTube video has not premiered yet ({self.reason})"
            if self.reason
            else "yt-dlp failed: YouTube video has not premiered or gone live yet"
        )
        super().__init__(status_code=400, detail=detail)


def _youtube_error_is_postlive_processing(low_err: str) -> bool:
    """Match YouTube's playability reason for an ended stream awaiting replay."""
    return "live stream recording is not available" in low_err


def _youtube_error_is_post_live_unplayable(error_text: str) -> bool:
    """Return True when YouTube reports an ended live stream replay is unplayable."""
    return _youtube_error_is_postlive_processing(str(error_text or "").lower())


def _youtube_error_upcoming_reason(error_text: str) -> str | None:
    """Extract upcoming / premiere timing reason from YouTube extractor error."""
    if not error_text:
        return None
    patterns = (
        r"\b(premieres [^.\n]+)",
        r"\b(this live event will begin [^.\n]+)",
        r"\b(live event will begin [^.\n]+)",
    )
    saw_prefixed_line = False
    for raw_line in str(error_text).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.upper().startswith("WARNING:"):
            saw_prefixed_line = True
            continue
        err_match = re.match(r"ERROR:\s+(?:\[[^\]]+\]\s+\S+:\s+)?(.+)", line, re.I)
        if err_match:
            saw_prefixed_line = True
            target = err_match.group(1)
        elif saw_prefixed_line:
            continue
        else:
            target = line
        for pattern in patterns:
            m = re.search(pattern, target, re.IGNORECASE)
            if m:
                clean = m.group(1).strip().rstrip(".,;!?:\"'")
                if clean:
                    return clean[0].upper() + clean[1:]
    return None


def _youtube_error_is_upcoming(error_text: str) -> bool:
    """Return True when YouTube reports an unpremiered or upcoming live event."""
    return _youtube_error_upcoming_reason(error_text) is not None


class ResolverCancelledError(Exception):
    """Raised when an in-flight resolver operation is cancelled."""


_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_SUBPROCESS_POPEN = subprocess.Popen
_RESOLVE_EXEC_CONTEXT = threading.local()
_DEFAULT_POPEN_STDOUT_CAP_BYTES = 4 * 1024 * 1024
_DEFAULT_POPEN_STDERR_CAP_BYTES = 256 * 1024


def _current_should_cancel() -> Callable[[], bool] | None:
    return getattr(_RESOLVE_EXEC_CONTEXT, "should_cancel", None)


def _current_max_stdout_bytes() -> int | None:
    return getattr(_RESOLVE_EXEC_CONTEXT, "max_stdout_bytes", None)


def _check_cancelled(should_cancel: Callable[[], bool] | None = None) -> None:
    cb = should_cancel if should_cancel is not None else _current_should_cancel()
    if cb is not None and cb():
        raise ResolverCancelledError("resolver cancelled")


@contextmanager
def resolve_cancel_scope(
    should_cancel: Callable[[], bool] | None = None,
    *,
    max_stdout_bytes: int | None = None,
):
    """Install a thread-local cancellation predicate and/or stdout byte cap.

    Nested scopes compose cancellation predicates (parent OR child) and keep
    the tighter ``max_stdout_bytes`` cap.
    """
    prev_cancel = _current_should_cancel()
    prev_max = _current_max_stdout_bytes()

    if prev_cancel is None:
        effective_cancel = should_cancel
    elif should_cancel is None:
        effective_cancel = prev_cancel
    else:
        effective_cancel = lambda: bool(prev_cancel() or should_cancel())  # noqa: E731

    if prev_max is None:
        effective_max = max_stdout_bytes
    elif max_stdout_bytes is None:
        effective_max = prev_max
    else:
        effective_max = min(prev_max, max_stdout_bytes)

    _RESOLVE_EXEC_CONTEXT.should_cancel = effective_cancel
    _RESOLVE_EXEC_CONTEXT.max_stdout_bytes = effective_max
    try:
        yield
    finally:
        _RESOLVE_EXEC_CONTEXT.should_cancel = prev_cancel
        _RESOLVE_EXEC_CONTEXT.max_stdout_bytes = prev_max


@contextmanager
def _replace_resolve_cancel_scope(
    should_cancel: Callable[[], bool] | None = None,
    *,
    max_stdout_bytes: int | None = None,
):
    """Replace the thread-local cancellation predicate without composing parent."""
    prev_cancel = _current_should_cancel()
    prev_max = _current_max_stdout_bytes()

    if prev_max is None:
        effective_max = max_stdout_bytes
    elif max_stdout_bytes is None:
        effective_max = prev_max
    else:
        effective_max = min(prev_max, max_stdout_bytes)

    _RESOLVE_EXEC_CONTEXT.should_cancel = should_cancel
    _RESOLVE_EXEC_CONTEXT.max_stdout_bytes = effective_max
    try:
        yield
    finally:
        _RESOLVE_EXEC_CONTEXT.should_cancel = prev_cancel
        _RESOLVE_EXEC_CONTEXT.max_stdout_bytes = prev_max


def _terminate_proc_group(proc: subprocess.Popen) -> None:
    """Terminate a spawned subprocess and its process group cleanly."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError, PermissionError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=0.2)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _read_bounded_temp(handle, limit: int) -> str:
    try:
        handle.flush()
        handle.seek(0)
        raw = handle.read(max(0, int(limit)))
        return raw.decode("utf-8", "replace")
    except Exception:
        return ""


_EMPTY_LIVE_STATUS_TOKENS = frozenset({"", "na", "n/a", "none", "null"})


def _normalize_live_status(raw: object) -> str:
    val = str(raw or "").strip().lower()
    return "" if val in _EMPTY_LIVE_STATUS_TOKENS else val


def _read_bounded_json(resp, *, max_bytes: int) -> Any:
    """Read and parse a JSON HTTP response while enforcing a hard byte cap."""
    try:
        raw = resp.read(max_bytes + 1)
    except TypeError:
        raw = resp.read()
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8", "replace")
    else:
        raw_bytes = bytes(raw or b"")
    if len(raw_bytes) > max_bytes:
        raise ValueError("response too large")
    return json.loads(raw_bytes.decode("utf-8", "replace"))


# Compact resolver runtime telemetry for /status and /runtime/capabilities.
_RESOLVER_RUNTIME_LOCK = threading.Lock()
_RESOLVER_RUNTIME_STATE: dict[str, object] = {
    "provider": "",
    "effective_format": "",
    "transport": "",
    "last_outcome_category": "unknown",
    "last_error": "",
    "last_attempt_unix": 0.0,
    "last_success_unix": 0.0,
}

_ERR_URL_RE = re.compile(r"(?:https?|ftp|rtmps?|rtsps?|wss?|file)://\S+", re.IGNORECASE)
_ERR_COOKIES_OPT_RE = re.compile(
    r"(--cookies(?:-from-browser)?(?:=|\s+))(?!(?:or|for|to|and|when|with)\b)\S+",
    re.IGNORECASE,
)
_ERR_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+\S+", re.IGNORECASE)
_ERR_SECRET_KV_RE = re.compile(
    r"\b(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|sig|"
    r"signature|hdnts|x-plex-token|x-emby-token|x-mediabrowser-token|password|passwd|"
    r"secret|cookie|set-cookie|session(?:_id|id)?)\s*([=:])\s*\S+",
    re.IGNORECASE,
)
_ERR_QUERY_RE = re.compile(r"\?[A-Za-z0-9_.%-]+=[^\s'\"<>]*")
_ERR_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s'\"<>]+")
_ERR_UNIX_PATH_RE = re.compile(r"(^|[\s'\"(=:<\[,])(?:~(?=/))?/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+")
_ERR_REL_COOKIE_PATH_RE = re.compile(
    r"(^|[\s'\"(=:<\[,])(?:\.{1,2}/[^\s'\"<>:;,)]+|\S*cookies[^\s'\"<>:;,)]*\.(?:txt|sqlite|db))",
    re.IGNORECASE,
)
_ERR_NETSCAPE_COOKIE_ROW_RE = re.compile(r"\S+\t(?:TRUE|FALSE)\t[^\r\n]*")


def scrub_resolver_error(error_text: object) -> str:
    """Redact URLs, query tokens, credentials, and local paths from resolver diagnostics."""
    text = str(error_text or "").strip()
    if not text:
        return ""
    text = _ERR_NETSCAPE_COOKIE_ROW_RE.sub("[redacted-cookie]", text)
    text = _ERR_URL_RE.sub("[redacted-url]", text)
    text = _ERR_COOKIES_OPT_RE.sub(r"\1[redacted-path]", text)
    text = _ERR_AUTH_SCHEME_RE.sub(r"\1 [redacted]", text)
    text = _ERR_SECRET_KV_RE.sub(r"\1\2[redacted]", text)
    text = _ERR_WIN_PATH_RE.sub("[redacted-path]", text)
    text = _ERR_UNIX_PATH_RE.sub(r"\1[redacted-path]", text)
    text = _ERR_REL_COOKIE_PATH_RE.sub(r"\1[redacted-path]", text)
    text = _ERR_QUERY_RE.sub("?[redacted]", text)
    return text


def get_resolver_runtime_state() -> dict[str, object]:
    with _RESOLVER_RUNTIME_LOCK:
        return dict(_RESOLVER_RUNTIME_STATE)


def _update_resolver_runtime_state(
    *,
    provider: str,
    effective_format: str,
    transport: str,
    outcome_category: str,
    error: str = "",
    success: bool = False,
) -> None:
    now_ts = time.time()
    safe_error = scrub_resolver_error(error)[:1200]
    with _RESOLVER_RUNTIME_LOCK:
        _RESOLVER_RUNTIME_STATE["provider"] = str(provider or "").strip().lower()
        _RESOLVER_RUNTIME_STATE["effective_format"] = str(effective_format or "").strip()
        _RESOLVER_RUNTIME_STATE["transport"] = str(transport or "").strip().lower()
        _RESOLVER_RUNTIME_STATE["last_outcome_category"] = (
            str(outcome_category or "unknown").strip().lower() or "unknown"
        )
        _RESOLVER_RUNTIME_STATE["last_error"] = safe_error
        _RESOLVER_RUNTIME_STATE["last_attempt_unix"] = float(now_ts)
        if success:
            _RESOLVER_RUNTIME_STATE["last_success_unix"] = float(now_ts)


def _categorize_resolver_error(error_text: str) -> str:
    low = str(error_text or "").strip().lower()
    if not low:
        return "resolve_error"
    if _youtube_error_is_botcheck(low):
        return "botcheck"
    if _youtube_error_upcoming_reason(low):
        return "upcoming_stream"
    if "requested format is not available" in low or "only images are available" in low:
        return "format_unavailable"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "http error" in low or " 403 " in f" {low} " or " 429 " in f" {low} ":
        return "http_error"
    return "resolve_error"


def _rumble_error_is_http_challenge(error_text: str) -> bool:
    """Return whether Rumble's metadata request was rejected with HTTP 403."""
    low = str(error_text or "").strip().lower()
    return bool("http error 403" in low or "403 forbidden" in low or re.search(r"\b403\b", low))


def _rumble_impersonation_unavailable(error_text: str) -> bool:
    low = str(error_text or "").strip().lower()
    return "impersonate target" in low and "not available" in low


# =========================
# URL helpers
# =========================

USER_MEDIA_URL_SCHEMES = media_identity.MEDIA_URL_SCHEMES
RESOLVED_HTTP_STREAM_SCHEMES = media_identity.HTTP_MEDIA_URL_SCHEMES


def extract_first_url(text: str) -> str:
    """Extract the first http(s) or rtsp(s) URL from a blob of shared text."""
    if not text:
        return text
    text = text.strip()
    m = re.search(r"(?:https?|rtsps?)://\S+", text, re.IGNORECASE)
    return m.group(0) if m else text


def normalize_shared_url(url: str) -> str:
    """Trim punctuation commonly attached by share text/markdown wrappers."""
    if not url:
        return url
    u = url.strip().strip("<>'\"`")

    # Remove obvious trailing punctuation while keeping valid URL characters.
    while u and u[-1] in ",.;!?":
        u = u[:-1]

    # Balance unmatched closing wrappers that often appear in markdown/chat text.
    pairs = {")": "(", "]": "[", "}": "{"}
    for close, open_ in pairs.items():
        while u.endswith(close) and u.count(close) > u.count(open_):
            u = u[:-1]

    return u


def validate_user_url(raw: str) -> str:
    """Normalize and validate a user-supplied URL.

    We intentionally only allow http/https/rtsp/rtsps in API entrypoints to
    avoid handing mpv local file paths or protocol-smuggled inputs from
    untrusted clients.
    """
    u = normalize_shared_url(extract_first_url(raw or ""))
    if not u:
        raise HTTPException(status_code=400, detail="Missing url")
    # One parser for ingestion and serialization. Validating with urlparse and
    # serializing with urlsplit().port meant a malformed port passed here and
    # raised later, poisoning every payload that carried the item.
    parsed = url_boundary.parse_url(u)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Invalid url")
    if parsed.scheme not in USER_MEDIA_URL_SCHEMES:
        raise HTTPException(
            status_code=400,
            detail="Unsupported URL scheme (http, https, rtsp, or rtsps only)",
        )
    if not parsed.hostname:
        raise HTTPException(status_code=400, detail="Invalid url host")
    if url_boundary.is_forbidden_ip_literal(parsed.hostname) or url_boundary.has_forbidden_resolved_address(parsed.hostname):
        raise HTTPException(status_code=400, detail="Unsupported URL host")
    scheme_sep = u.find("://")
    if scheme_sep > 0:
        u = f"{u[:scheme_sep].lower()}{u[scheme_sep:]}"
    return u


def validate_resolved_stream_url(raw: object) -> str:
    """Validate a stream or audio URL emitted by an external resolver.

    Prevents a compromised or hostile extractor/Invidious response from handing
    mpv non-network protocols (file://, edl://, av://), RTSP sockets, CLI
    option tokens, or link-local metadata addresses.
    """
    u = str(raw or "").strip()
    parsed = url_boundary.parse_url(u)
    if (
        parsed is None
        or parsed.scheme not in RESOLVED_HTTP_STREAM_SCHEMES
        or not parsed.hostname
        or url_boundary.is_forbidden_ip_literal(parsed.hostname)
        or url_boundary.has_forbidden_resolved_address(parsed.hostname)
    ):
        raise HTTPException(status_code=400, detail="Resolver returned an unsupported stream URL")
    return u


def url_hostname(u: object) -> str:
    """Return the lowercased hostname, or "" when the URL is malformed."""
    return media_identity.url_hostname(u)


def is_youtube_url(u: str) -> bool:
    return media_identity.is_youtube_url(u)


def youtube_id_from_url(u: str) -> str | None:
    """Extract a YouTube video id from common URL shapes."""
    return media_identity.youtube_id_from_url(u)


def provider_from_url(u: str) -> str:
    """Classify a URL's provider via canonical ``media_identity`` rules."""
    return media_identity.classify_provider(
        u,
        is_upload_url_fn=upload_store.is_upload_url,
    )


# =========================
# Stream + metadata resolution
# =========================


def run(
    argv: list[str], check: bool = True, timeout: int | None = None
) -> subprocess.CompletedProcess:
    should_cancel = _current_should_cancel()
    max_stdout_bytes = _current_max_stdout_bytes()

    if should_cancel is None and max_stdout_bytes is None:
        try:
            return subprocess.run(
                argv, text=True, capture_output=True, check=check, timeout=timeout
            )
        except FileNotFoundError as e:
            # Test/host environments may not have yt-dlp installed.
            # Return a failed process so callers can use normal fallback logic.
            return subprocess.CompletedProcess(argv, 127, "", str(e))
        except subprocess.TimeoutExpired as e:
            # Title/metadata lookups should degrade to fallback behavior rather than
            # surfacing an exception through request handlers.
            stdout = e.stdout if isinstance(e.stdout, str) else ""
            stderr = e.stderr if isinstance(e.stderr, str) else ""
            detail = stderr or f"Command timed out after {timeout}s"
            return subprocess.CompletedProcess(argv, 124, stdout, detail)

    if should_cancel is not None and should_cancel():
        raise ResolverCancelledError("resolver cancelled")

    # Preserve tests that monkeypatch resolver.subprocess.run directly.
    if subprocess.run is not _ORIG_SUBPROCESS_RUN and subprocess.Popen is _ORIG_SUBPROCESS_POPEN:
        try:
            res = subprocess.run(argv, text=True, capture_output=True, check=check, timeout=timeout)
        except FileNotFoundError as e:
            return subprocess.CompletedProcess(argv, 127, "", str(e))
        except subprocess.TimeoutExpired as e:
            stdout = e.stdout if isinstance(e.stdout, str) else ""
            stderr = e.stderr if isinstance(e.stderr, str) else ""
            detail = stderr or f"Command timed out after {timeout}s"
            return subprocess.CompletedProcess(argv, 124, stdout, detail)
        if should_cancel is not None and should_cancel():
            raise ResolverCancelledError("resolver cancelled")
        if max_stdout_bytes is not None:
            raw_out = res.stdout if isinstance(res.stdout, str) else ""
            if len(raw_out.encode("utf-8", "replace")) > max_stdout_bytes:
                return subprocess.CompletedProcess(
                    argv, 125, "", f"Command output exceeded {max_stdout_bytes} bytes"
                )
        return res

    stdout_cap = (
        max_stdout_bytes if max_stdout_bytes is not None else _DEFAULT_POPEN_STDOUT_CAP_BYTES
    )
    proc_deadline = (time.monotonic() + float(timeout)) if timeout is not None else None

    with tempfile.TemporaryFile(mode="w+b") as out_f, tempfile.TemporaryFile(mode="w+b") as err_f:
        try:
            proc = subprocess.Popen(
                argv,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
            )
        except FileNotFoundError as e:
            return subprocess.CompletedProcess(argv, 127, "", str(e))

        rc: int | None = None
        try:
            while True:
                rc = proc.poll()
                if should_cancel is not None and should_cancel():
                    _terminate_proc_group(proc)
                    raise ResolverCancelledError("resolver cancelled")
                if max_stdout_bytes is not None:
                    try:
                        out_size = os.fstat(out_f.fileno()).st_size
                    except OSError:
                        out_size = 0
                    if out_size > max_stdout_bytes:
                        _terminate_proc_group(proc)
                        return subprocess.CompletedProcess(
                            argv,
                            125,
                            "",
                            f"Command output exceeded {max_stdout_bytes} bytes",
                        )
                if rc is not None:
                    break
                if proc_deadline is not None and time.monotonic() >= proc_deadline:
                    _terminate_proc_group(proc)
                    stdout_text = _read_bounded_temp(out_f, stdout_cap)
                    stderr_text = _read_bounded_temp(err_f, _DEFAULT_POPEN_STDERR_CAP_BYTES)
                    detail = stderr_text or f"Command timed out after {timeout}s"
                    return subprocess.CompletedProcess(argv, 124, stdout_text, detail)
                time.sleep(0.03)
        except BaseException:
            _terminate_proc_group(proc)
            raise

        if should_cancel is not None and should_cancel():
            raise ResolverCancelledError("resolver cancelled")
        try:
            final_out_size = os.fstat(out_f.fileno()).st_size
        except OSError:
            final_out_size = 0
        if final_out_size > stdout_cap:
            return subprocess.CompletedProcess(
                argv,
                125,
                "",
                f"Command output exceeded {stdout_cap} bytes",
            )
        stdout_text = _read_bounded_temp(out_f, stdout_cap)
        stderr_text = _read_bounded_temp(err_f, _DEFAULT_POPEN_STDERR_CAP_BYTES)
        if check and rc != 0:
            raise subprocess.CalledProcessError(
                rc, argv, output=stdout_text, stderr=stderr_text
            )
        return subprocess.CompletedProcess(argv, rc, stdout_text, stderr_text)


def _truthy(v: object) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _runtime_settings() -> dict:
    try:
        from . import state

        s = state.get_settings() if hasattr(state, "get_settings") else {}
        return s if isinstance(s, dict) else {}
    except Exception:
        return {}


def _invidious_enabled(settings: dict | None = None) -> bool:
    s = settings if isinstance(settings, dict) else _runtime_settings()
    if "youtube_use_invidious" in s:
        return bool(s.get("youtube_use_invidious"))
    return _truthy(runtime_config.snapshot().raw("USE_INVIDIOUS"))


def _invidious_base(settings: dict | None = None) -> str:
    s = settings if isinstance(settings, dict) else _runtime_settings()
    base = str(s.get("youtube_invidious_base") or "").strip()
    if not base:
        base = runtime_config.snapshot().text("INVIDIOUS_BASE")
    return base.rstrip("/")


def _has_opt(argv: list[str], opt: str) -> bool:
    return any(p == opt or p.startswith(opt + "=") for p in argv)


def _without_opts(argv: list[str], *opts: str) -> list[str]:
    opt_set = {str(opt or "").strip() for opt in opts if str(opt or "").strip()}
    if not opt_set:
        return list(argv or [])
    out: list[str] = []
    skip_next = False
    for part in list(argv or []):
        text = str(part or "")
        if skip_next:
            skip_next = False
            continue
        matched = False
        for opt in opt_set:
            if text == opt:
                skip_next = True
                matched = True
                break
            if text.startswith(opt + "="):
                matched = True
                break
        if not matched:
            out.append(text)
    return out


def _youtube_error_is_botcheck(low_err: str) -> bool:
    low = (low_err or "").replace("’", "'")
    return (
        "not a bot" in low
        or "sign in to confirm you're not a bot" in low
        or "confirm you're not a bot" in low
        or "confirm you are not a bot" in low
        or "use --cookies-from-browser or --cookies" in low
    )


def _youtube_strategy_related_retry(low_err: str) -> bool:
    if (
        _youtube_error_is_botcheck(low_err)
        or "challenge solving failed" in low_err
        or "remote component challenge solver script" in low_err
        or "remote components are disabled" in low_err
        or "signature extraction failed" in low_err
        or "po token" in low_err
        or "http error 403" in low_err
        or "403 forbidden" in low_err
    ):
        return True
    if "cookie" in low_err and any(
        tok in low_err
        for tok in (
            "no longer valid",
            "invalid",
            "expired",
            "could not find",
            "does not exist",
            "permission denied",
            "no such file",
            "failed to load",
            "cannot read",
        )
    ):
        return True
    return False


def _format_related_retry(low_err: str) -> bool:
    return (
        "requested format is not available" in low_err or "only images are available" in low_err
    )


def _classify_strategy_failure(provider: str, stderr_text: str, returncode: int) -> str:
    """Classify a failed yt-dlp attempt for strategy/candidate retry control."""
    if returncode == 127:
        return "terminal"
    err = str(stderr_text or "")
    low_err = err.lower()
    if provider == "youtube" and (
        _youtube_error_is_unavailable(err)
        or _youtube_error_is_upcoming(err)
        or _youtube_error_is_post_live_unplayable(err)
    ):
        return "terminal"
    if _format_related_retry(low_err):
        return "format_retry"
    if _youtube_strategy_related_retry(low_err):
        return "strategy_retry"
    return "generic"


def _is_authoritative_youtube_cookie_error(stderr_text: str, returncode: int) -> bool:
    """Return True only when a cookie-authenticated failure reflects a real video/access reason.

    Transient timeouts (rc 124), stdout caps (rc 125), missing binaries (rc 127),
    format mismatches, challenge/HTTP-403 retries, and invalid-cookie errors must
    NOT mask a subsequent public strategy's ``YouTubeBotCheckError``, or callers
    lose the actionable cookies/Invidious remediation prompt.
    """
    if returncode in (124, 125, 127):
        return False
    err = str(stderr_text or "").strip()
    if not err:
        return False
    low_err = err.lower()
    if (
        _youtube_error_is_botcheck(low_err)
        or _youtube_strategy_related_retry(low_err)
        or _format_related_retry(low_err)
    ):
        return False
    if any(
        tok in low_err
        for tok in (
            "timed out",
            "timeout",
            "http error",
            "connection reset",
            "connection aborted",
            "temporary failure",
            "network is unreachable",
            "eof occurred",
            "ssl:",
        )
    ):
        return False
    return bool(re.search(r"ERROR:\s+\[youtube", err, re.I))


_YTDLP_RESOLVE_TIMEOUT_SEC = 45
_YTDLP_TOTAL_RESOLVE_BUDGET_SEC = 60.0
_YTDLP_SOCKET_TIMEOUT_SEC = 15
_MAX_INFO_JSON_BYTES = 8 * 1024 * 1024
_MAX_INVIDIOUS_JSON_BYTES = 2 * 1024 * 1024
_MAX_OEMBED_JSON_BYTES = 256 * 1024
_NODE_MIN_MAJOR = 22
_NODE_SUPPORT_CACHE: dict[str, bool] = {}


def _node_runtime_supported(binary: str) -> bool:
    """Return False when a real node binary is below yt-dlp's minimum major version."""
    path = str(binary or "").strip()
    if not path or not os.path.isfile(path):
        # Allow mocked paths (e.g. unit tests patching shutil.which) without spawning.
        return True
    cached = _NODE_SUPPORT_CACHE.get(path)
    if cached is not None:
        return cached
    supported = True
    try:
        proc = subprocess.run(
            [path, "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        ver = (proc.stdout or "").strip()
        m = re.match(r"^v?(\d+)(?:\.(\d+))?", ver)
        if proc.returncode == 0 and m:
            major = int(m.group(1))
            if major < _NODE_MIN_MAJOR:
                logger.warning(
                    "ytdlp_node_runtime_unsupported version=%s min_major=%d",
                    ver,
                    _NODE_MIN_MAJOR,
                )
                supported = False
    except Exception:
        pass
    _NODE_SUPPORT_CACHE[path] = supported
    return supported


def _which_supported_js_runtime(name: str) -> str | None:
    if name == "quickjs":
        return shutil.which("qjs") or shutil.which("quickjs")
    binary = shutil.which(name)
    if not binary:
        return None
    if name == "node" and not _node_runtime_supported(binary):
        return None
    return binary


def _preferred_js_runtime_spec() -> str:
    override = (
        os.getenv("RELAYTV_YTDLP_JS_RUNTIME") or os.getenv("YTDLP_JS_RUNTIME") or ""
    ).strip()

    if override:
        low = override.lower()
        if low in ("0", "false", "no", "off", "none", "disable", "disabled"):
            return ""
        if low != "auto":
            runtime_name, sep, explicit_path = override.partition(":")
            runtime_key = runtime_name.strip().lower()
            if sep and explicit_path.strip():
                if runtime_key == "node" and not _node_runtime_supported(explicit_path.strip()):
                    return ""
                return override
            if runtime_key in ("deno", "node", "quickjs"):
                if _which_supported_js_runtime(runtime_key):
                    return override
                logger.warning("configured_js_runtime_unavailable runtime=%s", override)
                return ""
            return override

    if str(os.getenv("RELAYTV_YTDLP_USE_NODE") or "").strip().lower() in ("1", "true", "yes", "on"):
        if _which_supported_js_runtime("node"):
            return "node"
        logger.warning("ytdlp_node_requested_but_unavailable")
        return ""

    for runtime_name in ("deno", "quickjs", "node"):
        if _which_supported_js_runtime(runtime_name):
            return runtime_name
    return ""


def _add_js_runtime(args: list[str], js_runtime: str) -> list[str]:
    res = list(args)
    if not _has_opt(res, "--js-runtimes") and js_runtime:
        res += ["--js-runtimes", js_runtime]
    return res


def _add_js_and_remote(args: list[str], js_runtime: str) -> list[str]:
    res = _add_js_runtime(args, js_runtime)
    if not _has_opt(res, "--remote-components"):
        res += ["--remote-components", "ejs:github"]
    return res


def _deduplicate_strategies(
    strategies: list[tuple[list[str], list[str]]],
) -> list[tuple[list[str], list[str]]]:
    out: list[tuple[list[str], list[str]]] = []
    seen: set[tuple[str, ...]] = set()
    for args_base, strategy_candidates in strategies:
        key = tuple(args_base)
        if key in seen:
            continue
        seen.add(key)
        out.append((args_base, strategy_candidates))
    return out


def _build_youtube_arm_safe_strategies(
    base: list[str], candidates: list[str]
) -> list[tuple[list[str], list[str]]]:
    has_cookie_auth = _has_opt(base, "--cookies") or _has_opt(base, "--cookies-from-browser")
    default_args = _without_opts(
        base, "--cookies", "--cookies-from-browser", "--js-runtimes", "--remote-components"
    )
    js_runtime = _preferred_js_runtime_spec()
    strategies: list[tuple[list[str], list[str]]] = []

    # Try local bundled yt-dlp-ejs first; fall back to remote GitHub EJS only
    # if local challenge solving fails or remote components are required.
    if has_cookie_auth:
        strategies.append((_add_js_runtime(base, js_runtime), candidates))
        strategies.append((_add_js_and_remote(base, js_runtime), candidates))

    challenge_public = _without_opts(base, "--cookies", "--cookies-from-browser")
    strategies.append((_add_js_runtime(challenge_public, js_runtime), candidates))
    strategies.append((_add_js_and_remote(challenge_public, js_runtime), candidates))
    strategies.append((default_args, candidates))

    return _deduplicate_strategies(strategies)


def _build_youtube_strategies(
    base: list[str], candidates: list[str]
) -> list[tuple[list[str], list[str]]]:
    has_cookie_auth = _has_opt(base, "--cookies") or _has_opt(base, "--cookies-from-browser")
    public_base = _without_opts(base, "--cookies", "--cookies-from-browser")
    default_args = _without_opts(
        base, "--cookies", "--cookies-from-browser", "--js-runtimes", "--remote-components"
    )
    js_runtime = _preferred_js_runtime_spec()
    strategies: list[tuple[list[str], list[str]]] = []

    # Preserve configured/profiled format selectors (e.g. display height/fps caps)
    # before falling back to yt-dlp's uncapped default ("") or "best".
    explicit_candidates = [c for c in candidates if c not in ("", "best", "b")]
    challenge_candidates = (
        list(dict.fromkeys([*explicit_candidates, "", "best"]))
        if any(c in ("", "best", "b") for c in candidates)
        else candidates
    )

    # Prefer local bundled yt-dlp-ejs before opting into remote GitHub scripts.
    if has_cookie_auth:
        strategies.append((_add_js_runtime(base, js_runtime), challenge_candidates))
        strategies.append((_add_js_and_remote(base, js_runtime), challenge_candidates))

    strategies.append((_add_js_runtime(public_base, js_runtime), challenge_candidates))
    strategies.append((_add_js_and_remote(public_base, js_runtime), challenge_candidates))
    strategies.append((default_args, candidates))

    if tuple(public_base) != tuple(default_args):
        strategies.append((public_base, candidates))

    return _deduplicate_strategies(strategies)


def build_ytdlp_base_args() -> list[str]:
    """Build yt-dlp extra args from env vars.

    Supported env vars:
      - YTDLP_ARGS: base extra args (existing behavior)
      - RELAYTV_YTDLP_JS_RUNTIME or YTDLP_JS_RUNTIME: `auto`, `deno`, `quickjs`, `node`, or explicit `runtime:path`
      - RELAYTV_YTDLP_USE_NODE: legacy override that forces '--js-runtimes node' (requires Node >= 22)
      - RELAYTV_YTDLP_COOKIES or YTDLP_COOKIES: path to Netscape cookies.txt, adds '--cookies <path>'
      - RELAYTV_YTDLP_COOKIES_FROM_BROWSER or YTDLP_COOKIES_FROM_BROWSER: adds '--cookies-from-browser <spec>'
    """
    base = (os.getenv("YTDLP_ARGS") or "").strip()
    parts: list[str] = []
    if base:
        try:
            parts = shlex.split(base)
        except ValueError as exc:
            logger.warning("ytdlp_args_parse_failed error=%s", scrub_resolver_error(exc))
            parts = []

    def add_opt(opt: str, val: str | None = None) -> None:
        if _has_opt(parts, opt):
            return
        parts.append(opt)
        if val is not None:
            parts.append(val)

    if not (_has_opt(parts, "--config-location") or _has_opt(parts, "--config-locations")):
        add_opt("--ignore-config")

    js_runtime = _preferred_js_runtime_spec()
    if js_runtime:
        add_opt("--js-runtimes", js_runtime)

    cookies_from = (
        os.getenv("RELAYTV_YTDLP_COOKIES_FROM_BROWSER")
        or os.getenv("YTDLP_COOKIES_FROM_BROWSER")
        or ""
    ).strip()
    if cookies_from:
        add_opt("--cookies-from-browser", cookies_from)

    settings = _runtime_settings()
    cookies_file = (
        runtime_config.snapshot().raw("RELAYTV_YTDLP_COOKIES")
        or os.getenv("YTDLP_COOKIES")
        or str(settings.get("youtube_cookies_path") or "").strip()
    )
    if cookies_file and has_usable_cookies_file(cookies_file):
        add_opt("--cookies", cookies_file)
    elif cookies_file:
        debug_log(
            "youtube",
            f"Skipping missing or empty cookies file: {scrub_resolver_error(cookies_file)}",
        )

    return ["yt-dlp", *parts, "--no-playlist"]


def _run_ytdlp_provider_command(
    url: str,
    base_args: list[str],
    command_args: list[str],
    *,
    timeout: int | None = None,
    deadline: float | None = None,
) -> tuple[subprocess.CompletedProcess, list[str], bool]:
    """Run yt-dlp and conditionally recover from Rumble's HTTP challenge.

    The ordinary request remains the fast path. Rumble alone gets one browser
    impersonation retry after an HTTP 403; applying impersonation globally can
    make other extractors slower or less reliable. The returned argv is the
    strategy that produced the final response so live playback can give the
    same options to mpv's yt-dlp hook.
    """

    def _invoke(args: list[str], call_timeout: int | None) -> subprocess.CompletedProcess:
        _check_cancelled()
        kwargs: dict[str, object] = {"check": False}
        if call_timeout is not None:
            kwargs["timeout"] = call_timeout
        return run([*args, *command_args, "--", url], **kwargs)

    selected_args = list(base_args)
    result = _invoke(selected_args, timeout)
    provider = provider_from_url(url)
    if (
        result.returncode != 0
        and (_has_opt(selected_args, "--cookies") or _has_opt(selected_args, "--cookies-from-browser"))
        and "does not look like a netscape format cookies file" in str(result.stderr or "").lower()
    ):
        _check_cancelled()
        cookie_retry_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                cap = int(math.ceil(remaining))
                cookie_retry_timeout = max(1, min(timeout, cap) if timeout is not None else cap)
            else:
                return result, selected_args, False
        selected_args = _without_opts(selected_args, "--cookies", "--cookies-from-browser")
        logger.warning(
            "ytdlp_strategy_retry provider=%s reason=invalid_cookies_file strategy=without_cookies",
            provider,
        )
        result = _invoke(selected_args, cookie_retry_timeout)
    challenged = provider == "rumble" and _rumble_error_is_http_challenge(result.stderr)
    if not challenged or _has_opt(selected_args, "--impersonate"):
        return result, selected_args, challenged

    _check_cancelled()
    retry_timeout = timeout
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result, selected_args, True
        cap = int(math.ceil(remaining))
        retry_timeout = max(1, min(timeout, cap) if timeout is not None else cap)
    selected_args = [*selected_args, "--impersonate", "chrome"]
    logger.info("ytdlp_strategy_retry provider=rumble reason=http_403 strategy=impersonate_chrome")
    return _invoke(selected_args, retry_timeout), selected_args, True


def resolve_streams_ytdlp(url: str):
    """
    Resolve direct stream URLs using yt-dlp.
    Returns: (video_url, audio_url_or_None)
    """

    def _log_resolve(msg: str) -> None:
        logger.debug("%s", msg)

    u = normalize_shared_url(url)
    provider = provider_from_url(u)
    try:
        from . import state, video_profile

        settings = state.get_settings() if hasattr(state, "get_settings") else {}
        profile = video_profile.get_profile() if hasattr(video_profile, "get_profile") else {}
    except Exception:
        settings = {}
        profile = {}
    host_arch = (platform.machine() or "").strip().lower()
    fmt = ytdlp_format_policy.effective_ytdlp_format(settings, provider=provider, profile=profile)
    base = build_ytdlp_base_args()
    candidates = [fmt, "best", "b", ""]
    av1_allowed = (
        bool(profile.get("av1_allowed"))
        if isinstance(profile, dict) and profile.get("av1_allowed") is not None
        else False
    )
    # A Pi 4 auto selector already contains its safe fallbacks. Retrying
    # with best, b or no -f would admit the very rendition it excluded.
    if ytdlp_format_policy.pi4_auto_profile(settings, provider=provider, profile=profile) or (
        is_youtube_url(u) and not av1_allowed and fmt
    ):
        candidates = [fmt]
    if is_youtube_url(u) and ytdlp_format_policy.youtube_progressive_startup_enabled(profile):
        candidates = ytdlp_format_policy.youtube_progressive_startup_candidates(
            settings, profile=profile
        )
    if is_youtube_url(u) and candidates and all("+" not in c and c != "" for c in candidates):
        # Muxed-only YouTube selectors (e.g. RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT=1
        # or progressive-first startup) fail on post_live replays because YouTube
        # serves only split DASH video+audio feeds while processing. Append
        # single-merge ('video+audio') fallbacks compatible with
        # postlive_relay.split_format_expression.
        cap = ytdlp_format_policy.extract_quality_cap_from_format(fmt) or 1080
        low_fmt = str(fmt or "").lower()
        split_fallbacks: list[str] = []
        if "vcodec^=avc1" in low_fmt and not av1_allowed:
            split_fallbacks.append(f"bestvideo[vcodec^=avc1][height<={cap}][fps<=30]+bestaudio")
        elif not av1_allowed:
            split_fallbacks.append(f"bestvideo[vcodec!*=av01][height<={cap}][fps<=60]+bestaudio")
        else:
            split_fallbacks.append(f"bestvideo[height<={cap}][fps<=60]+bestaudio")
        candidates = [*candidates, *split_fallbacks]
    candidates = list(dict.fromkeys(candidates))

    # For YouTube and Rumble, print live_status alongside the stream URLs: live and
    # just-ended (post_live) videos only expose segmented formats whose bare
    # URLs return 204 No Content, so they must not be handed to mpv directly.
    resolve_live_status = provider in {"youtube", "rumble"}
    output_args = (
        [
            "--socket-timeout",
            str(_YTDLP_SOCKET_TIMEOUT_SEC),
            "--print",
            "urls",
            "--print",
            "relaytv_format_available_at:%(requested_formats.0.available_at)s",
            "--print",
            "relaytv_available_at:%(available_at)s",
            "--print",
            "live_status",
        ]
        if resolve_live_status
        else ["--socket-timeout", str(_YTDLP_SOCKET_TIMEOUT_SEC), "-g"]
    )

    strategies: list[tuple[list[str], list[str]]] = [(base, candidates)]
    if is_youtube_url(u):
        strategies = _build_youtube_strategies(base, candidates)

    def _run_strategies(
        strategy_list: list[tuple[list[str], list[str]]],
    ) -> tuple[object, str, str, str, list[str], bool]:
        p_local = None
        err_local = ""
        selected_format = fmt or "auto"
        selected_candidate = fmt or ""
        selected_args: list[str] = list(base)
        rumble_challenge_seen = False

        auth_p_local = None
        auth_err_local = ""
        auth_selected_format = selected_format
        auth_selected_candidate = selected_candidate
        auth_selected_args: list[str] = list(base)

        budget_sec = max(0.0, float(_YTDLP_TOTAL_RESOLVE_BUDGET_SEC))
        deadline = time.monotonic() + budget_sec

        for args_base, strategy_candidates in strategy_list:
            _check_cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if p_local is None:
                    p_local = subprocess.CompletedProcess(
                        list(args_base),
                        124,
                        "",
                        f"yt-dlp resolve budget exhausted after {budget_sec:.1f}s",
                    )
                    err_local = p_local.stderr
                break

            strategy_has_cookies = _has_opt(args_base, "--cookies") or _has_opt(
                args_base, "--cookies-from-browser"
            )
            scrubbed_args = scrub_resolver_error(" ".join(args_base))
            debug_log(
                "youtube",
                f"Trying yt-dlp strategy: {scrubbed_args} (host_arch={host_arch or 'unknown'})",
            )
            _log_resolve(
                f"yt-dlp strategy start host_arch={host_arch or 'unknown'} args={scrubbed_args}"
            )
            abort_all = False
            all_format_retries = True
            for cand in strategy_candidates:
                _check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if p_local is None:
                        p_local = subprocess.CompletedProcess(
                            list(args_base),
                            124,
                            "",
                            f"yt-dlp resolve budget exhausted after {budget_sec:.1f}s",
                        )
                        err_local = p_local.stderr
                    abort_all = True
                    break

                attempt_timeout = max(
                    1, min(int(_YTDLP_RESOLVE_TIMEOUT_SEC), int(math.ceil(remaining)))
                )
                t_attempt = time.monotonic()
                command_args = list(output_args) if not cand else ["-f", cand, *output_args]
                attempt_format = cand or "auto"
                attempt_candidate = cand
                attempt_p, attempt_args, challenged = _run_ytdlp_provider_command(
                    u,
                    list(args_base),
                    command_args,
                    timeout=attempt_timeout,
                    deadline=deadline,
                )
                rumble_challenge_seen = rumble_challenge_seen or challenged
                elapsed_ms = int((time.monotonic() - t_attempt) * 1000)
                debug_log(
                    "youtube",
                    f"yt-dlp attempt completed in {elapsed_ms}ms (format={cand or 'auto'}) rc={attempt_p.returncode}",
                )
                _log_resolve(
                    f"yt-dlp attempt format={cand or 'auto'} rc={attempt_p.returncode} elapsed_ms={elapsed_ms}"
                )
                if attempt_p.returncode == 0 and (attempt_p.stdout or "").strip():
                    return (
                        attempt_p,
                        "",
                        attempt_format,
                        attempt_candidate,
                        attempt_args,
                        rumble_challenge_seen,
                    )

                attempt_err = (attempt_p.stderr or "").strip()
                low_err = attempt_err.lower()
                if attempt_err:
                    one_line = " ".join(scrub_resolver_error(attempt_err).splitlines())
                    if len(one_line) > 280:
                        one_line = one_line[:280] + "..."
                    debug_log(
                        "youtube",
                        f"yt-dlp stderr (format={cand or 'auto'}): {one_line}",
                    )

                if strategy_has_cookies and _is_authoritative_youtube_cookie_error(
                    attempt_err, int(attempt_p.returncode)
                ):
                    auth_p_local = attempt_p
                    auth_err_local = attempt_err
                    auth_selected_format = attempt_format
                    auth_selected_candidate = attempt_candidate
                    auth_selected_args = list(attempt_args)

                if (
                    (not strategy_has_cookies)
                    and auth_err_local
                    and _youtube_error_is_botcheck(low_err)
                ):
                    p_local = auth_p_local
                    err_local = auth_err_local
                    selected_format = auth_selected_format
                    selected_candidate = auth_selected_candidate
                    selected_args = list(auth_selected_args)
                else:
                    p_local = attempt_p
                    err_local = attempt_err
                    selected_format = attempt_format
                    selected_candidate = attempt_candidate
                    selected_args = list(attempt_args)

                classification = _classify_strategy_failure(
                    provider, attempt_err, int(attempt_p.returncode)
                )
                if classification == "terminal":
                    abort_all = True
                    all_format_retries = False
                    break
                if classification == "format_retry":
                    continue
                all_format_retries = False
                break

            if abort_all:
                break
            if all_format_retries and provider != "youtube":
                break
        return (
            p_local,
            err_local,
            selected_format,
            selected_candidate,
            selected_args,
            rumble_challenge_seen,
        )

    p = None
    err = ""
    selected_format = fmt or "auto"
    selected_candidate = fmt or ""
    selected_args = list(base)
    rumble_challenge_seen = False
    t0 = time.monotonic()
    if is_youtube_url(u) and ytdlp_format_policy.youtube_progressive_startup_enabled(profile):
        _log_resolve("youtube arm-safe staged resolver enabled")
        (
            p,
            err,
            selected_format,
            selected_candidate,
            selected_args,
            rumble_challenge_seen,
        ) = _run_strategies(_build_youtube_arm_safe_strategies(base, candidates))
    else:
        (
            p,
            err,
            selected_format,
            selected_candidate,
            selected_args,
            rumble_challenge_seen,
        ) = _run_strategies(strategies)

    if not p:
        _update_resolver_runtime_state(
            provider=provider,
            effective_format=selected_format,
            transport="yt-dlp",
            outcome_category="resolve_error",
            error="yt-dlp failed: empty process response",
            success=False,
        )
        raise HTTPException(status_code=400, detail="yt-dlp failed: empty process response")
    if p.returncode != 0 or not (p.stdout or "").strip():
        err = err or (p.stderr or "").strip()
        safe_err = scrub_resolver_error(err)
        outcome_category = (
            "provider_challenge"
            if provider == "rumble" and rumble_challenge_seen
            else _categorize_resolver_error(err)
        )
        _update_resolver_runtime_state(
            provider=provider,
            effective_format=selected_format,
            transport="yt-dlp",
            outcome_category=outcome_category,
            error=safe_err,
            success=False,
        )
        is_yt = is_youtube_url(u) or provider == "youtube" or "[youtube]" in err.lower()
        if is_yt and _youtube_error_is_postlive_processing(err.lower()):
            raise YouTubePostLiveProcessingError(u)
        upcoming_reason = _youtube_error_upcoming_reason(safe_err) if is_yt else None
        if upcoming_reason:
            raise YouTubeUpcomingError(reason=upcoming_reason, url=u)
        if is_yt and _youtube_error_is_botcheck(err.lower()):
            raise YouTubeBotCheckError(
                status_code=400,
                detail=(
                    "yt-dlp failed: YouTube requires anti-bot verification/cookies. "
                    "Configure RELAYTV_YTDLP_COOKIES (cookies.txt) or enable a working Invidious server. "
                    f"Details: {safe_err[:900]}"
                ),
            )
        if is_yt and _youtube_error_is_unavailable(err):
            raise YouTubeUnavailableError(
                status_code=400, detail=f"yt-dlp failed: {safe_err[:1200]}"
            )
        if provider == "rumble" and rumble_challenge_seen:
            if _rumble_impersonation_unavailable(err):
                reason = (
                    "browser impersonation is unavailable in this RelayTV runtime; "
                    "install yt-dlp with its curl-cffi extra"
                )
            else:
                reason = (
                    "Rumble's HTTP challenge continued with browser impersonation; "
                    "fresh cookies from the same network may be required"
                )
            raise HTTPException(
                status_code=400,
                detail=f"yt-dlp failed: {reason}. Details: {safe_err[:900]}",
            )
        raise HTTPException(status_code=400, detail=f"yt-dlp failed: {safe_err[:1200]}")

    lines = [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
    live_status = ""
    available_at = 0.0
    if resolve_live_status:
        media_lines: list[str] = []
        for line in lines:
            if line.startswith(("relaytv_format_available_at:", "relaytv_available_at:")):
                raw_available_at = line.split(":", 1)[1].strip()
                if raw_available_at and raw_available_at != "NA":
                    try:
                        candidate_available_at = float(raw_available_at)
                    except (TypeError, ValueError):
                        candidate_available_at = 0.0
                    if candidate_available_at > 0.0:
                        available_at = candidate_available_at
                continue
            media_lines.append(line)
        lines = media_lines
        if lines and not lines[-1].lower().startswith(("http://", "https://")):
            live_status = _normalize_live_status(lines[-1])
            lines = lines[:-1]
    total_ms = int((time.monotonic() - t0) * 1000)
    debug_log(
        "youtube", f"yt-dlp resolve succeeded in {total_ms}ms with {len(lines)} stream line(s)"
    )
    _log_resolve(f"yt-dlp resolve succeeded total_ms={total_ms} stream_lines={len(lines)}")
    _update_resolver_runtime_state(
        provider=provider,
        effective_format=selected_format,
        transport="yt-dlp",
        outcome_category="success",
        success=True,
    )
    if live_status in ("is_live", "post_live"):
        effective_args = list(selected_args)
        if not _args_specify_ip_family(effective_args) and _segment_host_prefers_ipv4(lines):
            effective_args.append("--force-ipv4")
        if _has_opt(effective_args, "--socket-timeout"):
            hook_args = list(effective_args)
        elif effective_args and not str(effective_args[0]).startswith("-"):
            hook_args = [
                effective_args[0],
                "--socket-timeout",
                str(_YTDLP_SOCKET_TIMEOUT_SEC),
                *effective_args[1:],
            ]
        else:
            hook_args = ["--socket-timeout", str(_YTDLP_SOCKET_TIMEOUT_SEC), *effective_args]
        # Live/post-live formats are segment feeds; their printed URLs serve
        # no data without per-segment parameters. Hand mpv the page URL so
        # its yt-dlp hook drives the manifest instead.
        logger.info(
            "ytdlp_live_stream_deferred_to_mpv live_status=%s url=%s",
            live_status,
            scrub_resolver_error(u),
        )
        return ResolvedStreams(
            stream=u,
            transport="mpv_ytdl",
            ytdl_format=selected_candidate,
            ytdl_raw_options=_mpv_ytdl_raw_options(hook_args),
            live_status=live_status,
            available_at=available_at,
            ytdlp_args=tuple(effective_args),
        )
    if not lines:
        raise HTTPException(status_code=400, detail="yt-dlp returned no stream URLs")
    if len(lines) == 1:
        return ResolvedStreams(
            stream=validate_resolved_stream_url(lines[0]),
            transport="yt-dlp",
            live_status=live_status,
            available_at=available_at,
        )
    return ResolvedStreams(
        stream=validate_resolved_stream_url(lines[0]),
        audio=validate_resolved_stream_url(lines[1]),
        transport="yt-dlp",
        live_status=live_status,
        available_at=available_at,
    )


def _normalize_invidious_stream_url(raw: object, resolved_base: str) -> str:
    url = str(raw or "").strip()
    if url.startswith("/") and not url.startswith("//"):
        url = f"{resolved_base}{url}"
    return validate_resolved_stream_url(url)


def resolve_streams_invidious(youtube_url: str, base: str | None = None):
    """
    Resolve streams via Invidious API (local=true for proxied videoplayback URLs).
    """
    resolved_base = (base or _invidious_base()).rstrip("/")
    if not resolved_base:
        raise HTTPException(status_code=400, detail="INVIDIOUS_BASE not set")

    vid = youtube_id_from_url(youtube_url)
    if not vid:
        raise HTTPException(status_code=400, detail="Could not extract YouTube video id")

    api_url = f"{resolved_base}/api/v1/videos/{quote(vid, safe='')}?{urlencode({'local': 'true'})}"
    _check_cancelled()
    try:
        with url_boundary.safe_urlopen(api_url, timeout=15) as r:
            data = _read_bounded_json(r, max_bytes=_MAX_INVIDIOUS_JSON_BYTES)
    except ResolverCancelledError:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=400, detail=f"Invidious API error: {scrub_resolver_error(e)}"
        )
    _check_cancelled()

    fmt_streams = data.get("formatStreams") or []
    adaptive = data.get("adaptiveFormats") or []

    # Prefer muxed streams (audio+video) if available
    muxed = [x for x in fmt_streams if isinstance(x, dict) and x.get("url")]
    if muxed:
        mp4_muxed = [x for x in muxed if "mp4" in str(x.get("mimeType", "")).lower()]
        pool = mp4_muxed or muxed

        def mux_score(x):
            br = int(x.get("bitrate") or 0)
            ql = str(x.get("qualityLabel") or "")
            m = re.search(r"(\d+)\s*p", ql)
            res = int(m.group(1)) if m else 0
            return (res, br)

        best = sorted(pool, key=mux_score, reverse=True)[0]
        return _normalize_invidious_stream_url(best["url"], resolved_base), None

    # Adaptive: choose best video + best audio
    vids = [
        x
        for x in adaptive
        if isinstance(x, dict)
        and x.get("url")
        and str(x.get("mimeType", "")).lower().startswith("video/")
    ]
    auds = [
        x
        for x in adaptive
        if isinstance(x, dict)
        and x.get("url")
        and str(x.get("mimeType", "")).lower().startswith("audio/")
    ]

    if not vids:
        raise HTTPException(status_code=400, detail="Invidious: no video streams found")

    def v_score(x):
        w = int(x.get("width") or 0)
        h = int(x.get("height") or 0)
        br = int(x.get("bitrate") or 0)
        return (h * w, br)

    def a_score(x):
        return int(x.get("bitrate") or 0)

    vbest = _normalize_invidious_stream_url(
        sorted(vids, key=v_score, reverse=True)[0]["url"], resolved_base
    )
    abest = (
        _normalize_invidious_stream_url(
            sorted(auds, key=a_score, reverse=True)[0]["url"], resolved_base
        )
        if auds
        else None
    )
    return vbest, abest


@dataclass
class _InflightStreamResolve:
    done: threading.Event = field(default_factory=threading.Event)
    subscribers: dict[int, Callable[[], bool] | None] = field(default_factory=dict)
    result: Any = None
    error: BaseException | None = None
    cancelling: bool = False


_RESOLVE_INFLIGHT_LOCK = threading.Lock()
_RESOLVE_INFLIGHT: dict[tuple[str, str], _InflightStreamResolve] = {}
_RESOLVE_SUB_SEQ = 0


def _resolver_strategy_fingerprint(settings: dict, provider: str = "other") -> str:
    s = settings if isinstance(settings, dict) else {}
    use_invid = _invidious_enabled(s)
    invid_base = _invidious_base(s)
    fmt_setting = str(s.get("ytdlp_format") or "").strip()
    quality_mode = ytdlp_format_policy.normalize_quality_mode(s.get("quality_mode"))
    quality_cap = str(s.get("quality_cap") or ytdlp_format_policy._user_cap(s) or "").strip()
    effective_fmt = ytdlp_format_policy.effective_ytdlp_format(s, provider=provider)
    cookie_path = (
        runtime_config.snapshot().raw("RELAYTV_YTDLP_COOKIES")
        or os.getenv("YTDLP_COOKIES")
        or str(s.get("youtube_cookies_path") or "").strip()
    )
    cookie_mtime_ns = 0
    if cookie_path:
        try:
            cookie_mtime_ns = os.stat(cookie_path).st_mtime_ns
        except OSError:
            cookie_mtime_ns = 0
    ytdlp_args = (os.getenv("YTDLP_ARGS") or "").strip()
    return json.dumps(
        [
            use_invid,
            invid_base,
            fmt_setting,
            quality_mode,
            quality_cap,
            effective_fmt,
            cookie_path,
            cookie_mtime_ns,
            ytdlp_args,
        ],
        separators=(",", ":"),
    )


def _resolve_streams_uncached(url: str, settings: dict):
    use_invid = _invidious_enabled(settings)
    invid_base = _invidious_base(settings)
    provider = provider_from_url(url)
    debug_log("resolver", f"Resolving streams for provider={provider} use_invidious={use_invid}")
    if use_invid and is_youtube_url(url):

        def _update_state(outcome: str, err: str = "", succ: bool = False):
            _update_resolver_runtime_state(
                provider=provider,
                effective_format="invidious_auto",
                transport="invidious",
                outcome_category=outcome,
                error=err,
                success=succ,
            )

        try:
            stream, audio = resolve_streams_invidious(url, base=invid_base)
            _check_cancelled()
            _update_state("success", succ=True)
            return stream, audio
        except ResolverCancelledError:
            raise
        except HTTPException as exc:
            _update_state(_categorize_resolver_error(str(exc.detail or "")), str(exc.detail or ""))
            raise
        except Exception as exc:
            _update_state("resolve_error", f"{type(exc).__name__}: {exc}")
            raise
    return resolve_streams_ytdlp(url)


def resolve_streams(url: str):
    """
    Hybrid resolver with multi-subscriber ref-counted in-flight coalescing:
      - YouTube -> Invidious if enabled (avoids bot checks)
      - Others -> yt-dlp
    """
    global _RESOLVE_SUB_SEQ

    caller_cancel = _current_should_cancel()
    if caller_cancel is not None and caller_cancel():
        raise ResolverCancelledError("resolver cancelled")

    captured_max_stdout = _current_max_stdout_bytes()
    settings = _runtime_settings()
    norm_url = normalize_shared_url(extract_first_url(url) or url)
    provider = provider_from_url(norm_url)
    key = (norm_url, _resolver_strategy_fingerprint(settings, provider=provider))

    for _coalesce_attempt in range(3):
        with _RESOLVE_INFLIGHT_LOCK:
            _RESOLVE_SUB_SEQ += 1
            sub_id = _RESOLVE_SUB_SEQ
            existing = _RESOLVE_INFLIGHT.get(key)
            if existing is not None and not existing.done.is_set() and not existing.cancelling:
                entry = existing
                entry.subscribers[sub_id] = caller_cancel
                is_leader = False
            else:
                entry = _InflightStreamResolve()
                entry.subscribers[sub_id] = caller_cancel
                _RESOLVE_INFLIGHT[key] = entry
                is_leader = True

        if is_leader:

            def _leader_should_cancel(
                _entry: _InflightStreamResolve = entry,
            ) -> bool:
                # Snapshot subscribers under lock, then evaluate predicates
                # outside _RESOLVE_INFLIGHT_LOCK to prevent lock-order inversions
                # and re-verify the subscriber set did not grow before cancelling.
                with _RESOLVE_INFLIGHT_LOCK:
                    if _entry.cancelling:
                        return True
                    subs = list(_entry.subscribers.items())
                for _sid, cb in subs:
                    if cb is None or not cb():
                        return False
                checked_ids = {sid for sid, _ in subs}
                with _RESOLVE_INFLIGHT_LOCK:
                    if _entry.cancelling:
                        return True
                    # If any new subscriber joined while predicates were unlocked
                    # (including when subs was empty), do not cancel underneath it.
                    if not set(_entry.subscribers.keys()).issubset(checked_ids):
                        return False
                    _entry.cancelling = True
                    if _RESOLVE_INFLIGHT.get(key) is _entry:
                        _RESOLVE_INFLIGHT.pop(key, None)
                    return True

            def _worker(
                _entry: _InflightStreamResolve = entry,
            ) -> None:
                try:
                    with _replace_resolve_cancel_scope(
                        _leader_should_cancel, max_stdout_bytes=captured_max_stdout
                    ):
                        _entry.result = _resolve_streams_uncached(url, settings)
                except BaseException as exc:
                    _entry.error = exc
                finally:
                    with _RESOLVE_INFLIGHT_LOCK:
                        if _RESOLVE_INFLIGHT.get(key) is _entry:
                            _RESOLVE_INFLIGHT.pop(key, None)
                    _entry.done.set()

            try:
                worker = threading.Thread(target=_worker, name="relaytv-resolve", daemon=True)
                worker.start()
            except BaseException as exc:
                # No worker will ever retire this entry: without this, every
                # later caller would join it and wait forever.
                with _RESOLVE_INFLIGHT_LOCK:
                    if _RESOLVE_INFLIGHT.get(key) is entry:
                        _RESOLVE_INFLIGHT.pop(key, None)
                entry.error = exc
                entry.done.set()
                raise

        try:
            while True:
                if entry.done.wait(timeout=0.04):
                    break
                if caller_cancel is not None and caller_cancel():
                    no_active_left = False
                    with _RESOLVE_INFLIGHT_LOCK:
                        entry.subscribers.pop(sub_id, None)
                        remaining = list(entry.subscribers.items())
                    all_remaining_cancelled = all(
                        cb is not None and cb() for _sid, cb in remaining
                    )
                    if all_remaining_cancelled:
                        remaining_ids = {sid for sid, _ in remaining}
                        with _RESOLVE_INFLIGHT_LOCK:
                            if set(entry.subscribers.keys()).issubset(remaining_ids):
                                entry.cancelling = True
                                if _RESOLVE_INFLIGHT.get(key) is entry:
                                    _RESOLVE_INFLIGHT.pop(key, None)
                                no_active_left = True
                    if no_active_left:
                        entry.done.wait(timeout=2.5)
                    raise ResolverCancelledError("resolver cancelled")
        finally:
            with _RESOLVE_INFLIGHT_LOCK:
                entry.subscribers.pop(sub_id, None)

        if caller_cancel is not None and caller_cancel():
            raise ResolverCancelledError("resolver cancelled")
        if isinstance(entry.error, ResolverCancelledError):
            # Another subscriber cancelled just before we joined; our own scope
            # is still active, so retry cleanly as a fresh leader.
            continue
        if entry.error is not None:
            raise entry.error
        return entry.result

    raise ResolverCancelledError("resolver cancelled")


def title_from_invidious(youtube_url: str, base: str | None = None) -> str | None:
    base = (base or _invidious_base()).rstrip("/")
    if not base:
        return None
    vid = youtube_id_from_url(youtube_url)
    if not vid:
        return None
    api_url = f"{base}/api/v1/videos/{quote(vid, safe='')}"
    try:
        with url_boundary.safe_urlopen(api_url, timeout=10) as r:
            data = _read_bounded_json(r, max_bytes=_MAX_INVIDIOUS_JSON_BYTES)
        t = data.get("title")
        return t.strip() if isinstance(t, str) and t.strip() else None
    except Exception:
        return None


_MAX_TITLE_STDOUT_BYTES = 64 * 1024


def title_from_ytdlp(url: str) -> str | None:
    """
    Fast title lookup using yt-dlp metadata (no download).
    """
    u = normalize_shared_url(url)
    with resolve_cancel_scope(max_stdout_bytes=_MAX_TITLE_STDOUT_BYTES):
        p, _selected_args, _challenged = _run_ytdlp_provider_command(
            u,
            build_ytdlp_base_args(),
            ["--no-check-formats", "--print", "%(title)s"],
            timeout=20,
        )
    if p.returncode != 0:
        return None
    t = (p.stdout or "").strip()
    return t if t else None


def youtube_oembed_info(youtube_url: str) -> dict | None:
    """Best-effort YouTube metadata fallback via oEmbed.

    This endpoint is lightweight and often succeeds even when yt-dlp metadata
    extraction is blocked/rate-limited. It can provide title + author_name.
    """
    u = normalize_shared_url(extract_first_url(youtube_url or ""))
    if not u:
        return None
    api_url = "https://www.youtube.com/oembed?" + urlencode({"url": u, "format": "json"})
    try:
        with url_boundary.safe_urlopen(api_url, timeout=10) as r:
            data = _read_bounded_json(r, max_bytes=_MAX_OEMBED_JSON_BYTES)
        if isinstance(data, dict) and data:
            return data
    except Exception:
        pass
    return None


# Cache for yt-dlp metadata lookups (thumbnails, titles) to avoid repeated calls.
#
# Was an unlocked dict with a TTL check but no eviction, so it grew for the
# life of the process — every distinct URL ever looked up kept its full
# yt-dlp JSON resident. Entries also expired only when read again, so a URL
# looked up once and never revisited was never released.
#
# Concurrent lookups of the same URL each ran their own yt-dlp subprocess,
# because nothing recorded that one was already in flight.
_YTDLP_INFO_CACHE: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
_YTDLP_INFO_TTL_SEC = env_int("YTDLP_INFO_TTL_SEC", 21600, minimum=0)
_YTDLP_INFO_CACHE_MAX = env_int("YTDLP_INFO_CACHE_MAX", 256, minimum=16)
_YTDLP_INFO_LOCK = threading.Lock()
class _InflightInfoLookup:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.waiters = 0
        self.cancelling = False
        self.result: dict | None = None


# One entry per URL currently being fetched, so a second caller waits for the
# first rather than spawning a duplicate subprocess. The result is handed to
# waiters directly: re-reading the cache loses it when the TTL is 0.
_YTDLP_INFO_INFLIGHT: dict[str, _InflightInfoLookup] = {}

_YTDLP_INFO_ALLOWED_KEYS = (
    "id",
    "title",
    "thumbnail",
    "channel",
    "uploader",
    "uploader_id",
    "webpage_url",
    "extractor",
    "extractor_key",
    "is_live",
    "live_status",
    "duration",
    "availability",
    "release_timestamp",
)


def _ytdlp_info_ttl_sec() -> int:
    if os.getenv("YTDLP_INFO_TTL_SEC") is not None:
        return env_int("YTDLP_INFO_TTL_SEC", _YTDLP_INFO_TTL_SEC, minimum=0)
    return max(0, int(_YTDLP_INFO_TTL_SEC))


def _ytdlp_info_cache_max() -> int:
    if os.getenv("YTDLP_INFO_CACHE_MAX") is not None:
        return env_int("YTDLP_INFO_CACHE_MAX", _YTDLP_INFO_CACHE_MAX, minimum=0)
    return max(0, int(_YTDLP_INFO_CACHE_MAX))


def _canonical_info_cache_key(url: str) -> str:
    u = normalize_shared_url(extract_first_url(url or ""))
    if not u:
        return ""
    if is_youtube_url(u):
        vid = youtube_id_from_url(u)
        if vid:
            return f"https://www.youtube.com/watch?v={quote(vid, safe='')}"
    return u


def _project_ytdlp_info(info: dict) -> dict:
    """Keep only compact scalar metadata fields RelayTV consumes."""
    if not isinstance(info, dict):
        return {}
    out: dict[str, object] = {}
    for key in _YTDLP_INFO_ALLOWED_KEYS:
        if key not in info:
            continue
        val = info.get(key)
        if key == "live_status":
            norm = _normalize_live_status(val)
            if norm:
                out[key] = norm
            elif val is not None:
                out[key] = ""
            continue
        if val is None:
            continue
        if isinstance(val, (str, int, float, bool)):
            out[key] = val
    return out


def _ytdlp_info_cached_locked(url: str, now: float) -> dict | None:
    """Return a live entry while the caller holds ``_YTDLP_INFO_LOCK``."""
    entry = _YTDLP_INFO_CACHE.get(url)
    if entry is None:
        return None
    ttl = _ytdlp_info_ttl_sec()
    if (now - entry[0]) >= ttl:
        _YTDLP_INFO_CACHE.pop(url, None)
        return None
    _YTDLP_INFO_CACHE.move_to_end(url)
    return entry[1]


def _ytdlp_info_cached(url: str, now: float) -> dict | None:
    """Return a live cache entry, evicting it if the TTL has passed."""
    with _YTDLP_INFO_LOCK:
        return _ytdlp_info_cached_locked(url, now)


def _ytdlp_info_store(url: str, now: float, data: dict) -> None:
    ttl = _ytdlp_info_ttl_sec()
    cache_max = _ytdlp_info_cache_max()
    with _YTDLP_INFO_LOCK:
        _YTDLP_INFO_CACHE[url] = (now, data)
        _YTDLP_INFO_CACHE.move_to_end(url)
        # Drop anything past its TTL first, then the least recently used.
        for stale in [
            k for k, (ts, _v) in _YTDLP_INFO_CACHE.items() if (now - ts) >= ttl
        ]:
            _YTDLP_INFO_CACHE.pop(stale, None)
        while len(_YTDLP_INFO_CACHE) > cache_max:
            _YTDLP_INFO_CACHE.popitem(last=False)


def reset_ytdlp_info_cache_for_tests() -> None:
    with _YTDLP_INFO_LOCK:
        _YTDLP_INFO_CACHE.clear()
        _YTDLP_INFO_INFLIGHT.clear()


def ytdlp_info(url: str) -> dict | None:
    """
    Fetch metadata via yt-dlp (no download) and return a projected dict that may include:
      - title
      - thumbnail
      - extractor / extractor_key
      - webpage_url
    Uses a small in-memory TTL cache.
    """
    u = normalize_shared_url(extract_first_url(url or ""))
    if not u:
        return {}
    cache_key = _canonical_info_cache_key(u)

    now = time.time()
    cached = _ytdlp_info_cached(cache_key, now)
    if cached is not None:
        return cached

    # Coordinate duplicates: whoever claims the URL fetches it, everyone else
    # waits for that result instead of spawning another yt-dlp.
    with _YTDLP_INFO_LOCK:
        # The previous owner may have completed between the optimistic cache
        # read above and this lock acquisition. Recheck before claiming a new
        # subprocess or that narrow window launches the same yt-dlp twice.
        cached = _ytdlp_info_cached_locked(cache_key, time.time())
        if cached is not None:
            return cached
        pending = _YTDLP_INFO_INFLIGHT.get(cache_key)
        owner = pending is None or pending.cancelling
        if owner:
            pending = _InflightInfoLookup()
            _YTDLP_INFO_INFLIGHT[cache_key] = pending
        else:
            pending.waiters += 1
    if not owner:
        # Bounded: a hung lookup must not pin every other caller forever, while
        # callers inside a cancel scope still abort promptly on supersession.
        try:
            wait_deadline = time.monotonic() + 45.0
            while time.monotonic() < wait_deadline:
                if pending.done.wait(timeout=0.05):
                    break
                _check_cancelled()
            return pending.result
        finally:
            with _YTDLP_INFO_LOCK:
                pending.waiters = max(0, pending.waiters - 1)

    caller_cancel = _current_should_cancel()

    def _info_owner_should_cancel() -> bool:
        if caller_cancel is None or not caller_cancel():
            return False
        with _YTDLP_INFO_LOCK:
            if pending.cancelling:
                return True
            if pending.waiters > 0:
                return False
            # Decided and unpublished in one critical section, so nobody can
            # join a lookup that is about to be killed.
            pending.cancelling = True
            if _YTDLP_INFO_INFLIGHT.get(cache_key) is pending:
                _YTDLP_INFO_INFLIGHT.pop(cache_key, None)
            return True

    try:
        with _replace_resolve_cancel_scope(
            _info_owner_should_cancel if caller_cancel is not None else None,
            max_stdout_bytes=_MAX_INFO_JSON_BYTES,
        ):
            p, _selected_args, _challenged = _run_ytdlp_provider_command(
                u,
                build_ytdlp_base_args(),
                ["--no-check-formats", "--skip-download", "-J"],
                timeout=20,
            )
        projected = None
        if p.returncode == 0:
            data = json.loads((p.stdout or "").strip() or "{}")
            if isinstance(data, dict) and data:
                projected = _project_ytdlp_info(data) or None
        if projected:
            pending.result = projected
            _ytdlp_info_store(cache_key, time.time(), projected)
        _check_cancelled()
        return projected
    except ResolverCancelledError:
        raise
    except Exception:
        return None
    finally:
        with _YTDLP_INFO_LOCK:
            if _YTDLP_INFO_INFLIGHT.get(cache_key) is pending:
                _YTDLP_INFO_INFLIGHT.pop(cache_key, None)
        pending.done.set()


def resolve_title(url: str) -> str:
    """
    Best-effort title resolver.
    - If YouTube + Invidious enabled: use Invidious API title
    - Else: use yt-dlp metadata title
    - Fallback: url
    """
    u = extract_first_url(url)
    settings = _runtime_settings()
    use_invid = _invidious_enabled(settings)
    invid_base = _invidious_base(settings)
    prov = provider_from_url(u)

    if prov == "rtsp":
        return _fallback_item_title(u, "rtsp")

    if prov == "youtube" and use_invid:
        t = title_from_invidious(u, base=invid_base)
        if t:
            return t

    t = title_from_ytdlp(u)
    return t or public_media.sanitize_public_url(u) or _provider_display_name(prov)


def _provider_display_name(provider: str) -> str:
    prov = str(provider or "").strip().lower()
    server_type = ""
    if prov == "jellyfin":
        # The jellyfin provider covers both server products; the configured
        # server type decides which brand the user actually sees.
        try:
            from . import state as _state

            server_type = str(_state.get_settings().get("jellyfin_server_type") or "")
        except Exception:
            server_type = ""
    return media_identity.provider_display_name(prov, jellyfin_server_type=server_type)


def _info_is_currently_live(info: object) -> bool:
    if not isinstance(info, dict):
        return False
    if bool(info.get("is_live")):
        return True
    live_status = str(info.get("live_status") or "").strip().lower()
    return live_status in ("is_live", "live")


def _apply_live_metadata(item: dict[str, object], info: object) -> bool:
    if not isinstance(item, dict) or not isinstance(info, dict):
        return False
    changed = False
    live_status = _normalize_live_status(info.get("live_status"))
    if live_status and item.get("live_status") != live_status:
        item["live_status"] = live_status
        changed = True
    is_live = _info_is_currently_live(info)
    if item.get("is_live") is not is_live:
        item["is_live"] = is_live
        changed = True
    return changed


_GENERIC_RTSP_SEGMENTS = re.compile(
    r"^(?:live\d*|stream\d*|ch\d+|channel\d+|channels?|main|sub|h264|h265|rtsp|media|video|videos|watch|streaming)$",
    re.IGNORECASE,
)


def _fallback_item_title(url: str, provider: str) -> str:
    prov = str(provider or "").strip().lower()
    safe_url = public_media.sanitize_public_url(url)
    try:
        parsed = url_boundary.parse_url(safe_url)
        parts = [seg for seg in str(parsed.path if parsed is not None else "").split("/") if seg]
        host = parsed.hostname if parsed is not None else ""

        if prov == "rtsp":
            for raw_seg in reversed(parts):
                seg = urllib.parse.unquote(raw_seg).strip()
                seg = re.sub(r"\.(?:sdp|m3u8|ts|mp4)$", "", seg, flags=re.IGNORECASE)
                seg_clean = re.sub(r"\s+", " ", seg.replace("-", " ").replace("_", " ")).strip()
                if seg_clean and not _GENERIC_RTSP_SEGMENTS.fullmatch(seg):
                    return f"{seg_clean} · {host}" if host else seg_clean
            return f"RTSP · {host}" if host else "RTSP"

        label = parts[-1] if parts else ""
        label = urllib.parse.unquote(label).strip()

        if prov == "rumble" and label:
            if label.lower().endswith(".html"):
                label = label[:-5]
            if re.match(r"^v[0-9a-z]+-", label, re.I):
                label = label.split("-", 1)[1]
        elif prov == "bitchute":
            if len(parts) >= 2 and parts[0].lower() == "video" and parts[1]:
                # BitChute links often expose only an opaque id; prefer a
                # human label over the raw token for lightweight notifications.
                return f"{_provider_display_name(prov)} video"

        label = label.replace("-", " ").replace("_", " ").strip()
        label = re.sub(r"\s+", " ", label)
        if label and label.lower() not in {"watch", "video", "videos"}:
            return label

        if host:
            return _provider_display_name(prov) if prov else host
    except Exception:
        pass
    return _provider_display_name(prov) if prov else (safe_url or "Video")


def enrich_item_metadata(item: dict[str, object]) -> bool:
    if not isinstance(item, dict):
        return False
    u = validate_user_url(str(item.get("url") or ""))
    prov = str(item.get("provider") or provider_from_url(u) or "other").strip().lower() or "other"
    if prov == "rtsp":
        return False
    changed = False
    raw_url = str(item.get("url") or "").strip()
    norm_u = normalize_shared_url(u)
    sanitized_u = public_media.sanitize_public_url(u)
    title = str(item.get("title") or "").strip()
    thumb = str(item.get("thumbnail") or "").strip()
    channel = str(item.get("channel") or "").strip()

    if prov == "youtube" or is_youtube_url(u):
        artwork = item
        info = ytdlp_info(u)
        if isinstance(info, dict):
            for k in ("channel", "uploader", "uploader_id"):
                v = info.get(k)
                if isinstance(v, str) and v.strip() and v.strip() != channel:
                    item["channel"] = v.strip()
                    channel = v.strip()
                    changed = True
                    break
            th = info.get("thumbnail")
            if isinstance(th, str) and th.strip() and th.strip() != thumb:
                # Queue notifications can read this item concurrently. Register
                # the replacement with the cache before exposing its URL.
                artwork = {**item, "thumbnail": th.strip()}
                artwork.pop("thumbnail_local", None)
                changed = True
            if _apply_live_metadata(item, info):
                changed = True
            t = info.get("title")
            if isinstance(t, str) and t.strip():
                clean_t = t.strip()
                placeholder_titles = {"", u, norm_u, raw_url, sanitized_u, "YouTube", "Video"}
                if title in placeholder_titles and clean_t != title:
                    item["title"] = clean_t
                    title = clean_t
                    changed = True
            if item.get("duration_sec") is None and not item.get("is_live"):
                raw_dur = info.get("duration")
                if (
                    isinstance(raw_dur, (int, float))
                    and not isinstance(raw_dur, bool)
                    and math.isfinite(raw_dur)
                    and raw_dur > 0
                ):
                    item["duration_sec"] = int(raw_dur)
                    changed = True
        attach_local_thumbnail(artwork)
        if artwork is not item:
            item.pop("thumbnail_local", None)
            item["thumbnail"] = artwork["thumbnail"]
            if artwork.get("thumbnail_local"):
                item["thumbnail_local"] = artwork["thumbnail_local"]
        if "_metadata_lightweight" in item:
            item.pop("_metadata_lightweight", None)
            changed = True
        return changed

    info = ytdlp_info(u)
    if isinstance(info, dict):
        t = info.get("title")
        if isinstance(t, str) and t.strip() and t.strip() != title:
            item["title"] = t.strip()
            title = t.strip()
            changed = True
        th = info.get("thumbnail")
        if isinstance(th, str) and th.strip() and th.strip() != thumb:
            item["thumbnail"] = th.strip()
            thumb = th.strip()
            changed = True
        for k in ("channel", "uploader", "uploader_id"):
            v = info.get(k)
            if isinstance(v, str) and v.strip() and v.strip() != channel:
                item["channel"] = v.strip()
                channel = v.strip()
                changed = True
                break
        if _apply_live_metadata(item, info):
            changed = True
        if item.get("duration_sec") is None and not item.get("is_live"):
            raw_dur = info.get("duration")
            if (
                isinstance(raw_dur, (int, float))
                and not isinstance(raw_dur, bool)
                and math.isfinite(raw_dur)
                and raw_dur > 0
            ):
                item["duration_sec"] = int(raw_dur)
                changed = True

    if not title or title in {u, norm_u, raw_url, sanitized_u}:
        resolved_title = resolve_title(u)
        if resolved_title and resolved_title != title:
            item["title"] = resolved_title
            changed = True

    attach_local_thumbnail(item)
    if "_metadata_lightweight" in item:
        item.pop("_metadata_lightweight", None)
        changed = True
    return changed


def make_item(input_text: str, *, lightweight: bool = False) -> dict:
    """
    Convert shared text into a playback/queue item dict.

    When lightweight=True, prefer a fast queue-friendly item build and defer
    expensive metadata lookups to background enrichment.
    """
    u = validate_user_url(input_text or "")

    prov = provider_from_url(u)

    if prov == "upload":
        item = upload_store.item_from_url(u)
        attach_local_thumbnail(item)
        return item

    if prov == "rtsp":
        return {
            "url": u,
            "provider": "rtsp",
            "title": _fallback_item_title(u, "rtsp"),
            "is_live": True,
        }

    # Title:
    # - YouTube: lightweight path uses Invidious/oEmbed
    # - Others: either lightweight fallback or yt-dlp metadata
    info = None
    title = None
    thumb = None
    channel = None

    if prov == "youtube":
        settings = _runtime_settings()
        use_invid = _invidious_enabled(settings)
        invid_base = _invidious_base(settings)
        if use_invid:
            title = title_from_invidious(u, base=invid_base)
        vid = youtube_id_from_url(u)
        if vid:
            thumb = f"https://i.ytimg.com/vi/{quote(vid, safe='')}/hqdefault.jpg"

        oembed = youtube_oembed_info(u)
        if isinstance(oembed, dict):
            if not title:
                t = oembed.get("title")
                if isinstance(t, str) and t.strip():
                    title = t.strip()
            a = oembed.get("author_name")
            if isinstance(a, str) and a.strip():
                channel = a.strip()
    elif not lightweight:
        info = ytdlp_info(u)
        if isinstance(info, dict):
            t = info.get("title")
            if isinstance(t, str) and t.strip():
                title = t.strip()
            th = info.get("thumbnail")
            if isinstance(th, str) and th.strip():
                thumb = th.strip()

            for k in ("channel", "uploader", "uploader_id"):
                v = info.get(k)
                if isinstance(v, str) and v.strip():
                    channel = v.strip()
                    break

        if not title:
            title = resolve_title(u)
    else:
        title = _fallback_item_title(u, prov)

    item = {
        "url": u,
        "provider": prov,
        "title": title or public_media.sanitize_public_url(u) or _provider_display_name(prov),
    }
    if channel:
        item["channel"] = channel
    if thumb:
        item["thumbnail"] = thumb
    if isinstance(info, dict):
        _apply_live_metadata(item, info)
    if lightweight:
        item["_metadata_lightweight"] = True

    attach_local_thumbnail(item)
    return item
