# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import contextlib
import functools
import inspect
from contextvars import ContextVar
from dataclasses import dataclass
import os
import threading
from ..config import env_bool as _env_bool, env_float as _env_float
from ..config import normalize_jellyfin_cast_watch_attribution, runtime_config
import time
import json
import hashlib
import re
from urllib import request as _urlrequest
from urllib import error as _urlerror
from urllib import parse as _urlparse
import platform
from .. import device_identity, media_identity, url_boundary
from ..debug import get_logger
from ..thumb_cache import attach_local_thumbnail

logger = get_logger("jellyfin_receiver")

_ORIG_URLOPEN = _urlrequest.urlopen

# The server is operator-configured, not trusted: a wrong port, a proxy error
# page, or a hostile host can stream without end into a small-memory device.
# Episode lists ask for up to 5000 rows, which reaches several MiB on real
# libraries, so the catalog cap leaves headroom above that.
_MAX_JSON_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_ERROR_BODY_BYTES = 8 * 1024


def _read_bounded(resp, max_bytes: int | None = None) -> bytes:
    """Read a whole upstream body, refusing one larger than ``max_bytes``."""
    limit = _MAX_JSON_RESPONSE_BYTES if max_bytes is None else int(max_bytes)
    raw = resp.read(limit + 1) or b""
    if len(raw) > limit:
        raise ValueError(f"upstream response exceeds {limit} bytes")
    return raw


def _origin_key(value: object) -> tuple[str, str, int] | None:
    parsed = url_boundary.parse_url(value)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    return (parsed.scheme, parsed.hostname, int(parsed.port or default_port))


def _same_server_origin(left: object, right: object) -> bool:
    lo = _origin_key(left)
    ro = _origin_key(right)
    return bool(lo and ro and lo == ro)


def _validate_receiver_server_url(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = url_boundary.parse_url(raw)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("server_url must be a valid http or https URL")
    if parsed.username or parsed.password:
        raise ValueError("server_url must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("server_url must not contain query parameters or fragments")
    if url_boundary.is_forbidden_ip_literal(
        parsed.hostname
    ) or url_boundary.has_forbidden_resolved_address(parsed.hostname):
        raise ValueError("server_url targets a forbidden address")
    return raw


def _safe_emby_header_param(value: object, fallback: str = "") -> str:
    raw = str(value or "").replace("\r", "").replace("\n", "").strip()
    if not raw:
        raw = fallback
    if not raw:
        return ""
    # Escape double quotes and backslashes so quoted MediaBrowser header fields
    # can never be broken out of, and percent-encode any non-ASCII codepoints so
    # http.client's latin-1 header encoding never raises UnicodeEncodeError.
    out: list[str] = []
    for ch in raw:
        if ch in {'"', "\\"}:
            out.append(_urlparse.quote(ch, safe=""))
        elif ord(ch) < 32 or ord(ch) == 127:
            continue
        elif ord(ch) > 126:
            out.append(_urlparse.quote(ch, safe=""))
        else:
            out.append(ch)
    cleaned = "".join(out).strip()
    return cleaned or fallback


class _SameOriginJellyfinRedirectHandler(_urlrequest.HTTPRedirectHandler):
    """Follow redirects only when scheme, host, and port stay on the exact origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = _urlparse.urljoin(req.full_url, str(newurl or ""))
        orig_origin = _origin_key(req.full_url)
        next_origin = _origin_key(resolved)
        if (
            orig_origin is None
            or next_origin is None
            or not url_boundary.is_allowed_outbound_http_url(resolved)
            or next_origin != orig_origin
        ):
            raise _urlerror.HTTPError(
                req.full_url, code, "cross-origin redirect rejected", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


# Built once: an opener carries no per-request state, and assembling its handler
# chain for every progress tick and artwork lookup is pure overhead.
_JELLYFIN_OPENER = url_boundary.safe_http_opener(_SameOriginJellyfinRedirectHandler())


def _invalidate_session_auth_on_401(
    *, generation: int | None = None, token_used: str = ""
) -> None:
    global _ACCESS_TOKEN, _AUTH_SESSION_ID
    with _LOCK:
        if generation is not None and generation != _CONFIG_GENERATION:
            return
        used = str(token_used or "").strip()
        if used and _ACCESS_TOKEN and used != _ACCESS_TOKEN:
            return
        if _AUTH_MODE == "user_login" or bool(_ACCESS_TOKEN):
            _ACCESS_TOKEN = ""
            _AUTH_SESSION_ID = ""
            _STATUS["authenticated"] = False
            _STATUS["auth_session_id"] = ""
    # Keep status and cache locks separate. A rejected API key also retires its catalog.
    _catalog_cache_clear()


def _open_http(
    req: _urlrequest.Request,
    *,
    timeout: float,
    generation: int | None = None,
    token_used: str = "",
    invalidate_on_401: bool = True,
):
    # The safe opener validates DNS answers at connect time. A pooled socket
    # already has a validated peer. Alternate transports still need the full check.
    if not url_boundary.is_syntactically_allowed_outbound_http_url(req.full_url):
        raise _urlerror.URLError("Blocked unsafe Jellyfin URL target")
    try:
        if _urlrequest.urlopen is not _ORIG_URLOPEN:
            if not url_boundary.is_allowed_outbound_http_url(req.full_url):
                raise _urlerror.URLError("Blocked unsafe Jellyfin URL target")
            return _urlrequest.urlopen(req, timeout=timeout)
        return _JELLYFIN_OPENER.open(req, timeout=timeout)
    except _urlerror.HTTPError as exc:
        if invalidate_on_401 and int(getattr(exc, "code", 0) or 0) == 401:
            _invalidate_session_auth_on_401(generation=generation, token_used=token_used)
        raise

_LOCK = threading.Lock()
_THREAD_LOCK = threading.Lock()

# Only the authenticated server socket selects cast credentials for media work.
# Context-local scope keeps concurrent browser requests on the client login.
#
# A ContextVar does not cross a thread boundary: work handed to a new thread or
# an executor starts at the default and silently reverts to client credentials.
# Anything that offloads cast work must carry the scope explicitly with
# ``run_in_catalog_scope``; ``cast_catalog_scope`` is the only place that sets it.
_CAST_CATALOG = ContextVar("jellyfin_cast_catalog", default=False)

# Serializes whole configuration transactions (connect / disconnect / rename /
# stop) against each other. _LOCK only guards individual _STATUS writes, which
# is not enough: a transaction spans several of them plus a network probe, and
# two overlapping ones interleave into a state neither caller asked for.
_TRANSACTION = threading.RLock()

# Bumped by every configuration transaction. Network work started under one
# generation must not publish its result under a later one: a probe of the
# outgoing server takes seconds, and landing late would pin the new server's
# address to the old server's identity.
_CONFIG_GENERATION = 0


@dataclass(frozen=True, repr=False)
class _RequestContext:
    """One secret-bearing, point-in-time view used by a network operation.

    ``repr`` is deliberately disabled: authentication material must not leak if
    a caller logs an exception or a local while debugging a failed request.
    """

    generation: int
    enabled: bool
    running: bool
    server_url: str
    device_id: str
    device_name: str
    client_name: str
    client_version: str
    username: str
    password: str
    auth_mode: str
    control_token: str
    catalog_token: str
    catalog_user_id: str
    authenticated: bool
    connected: bool
    last_register_ok: bool | None
    register_retry_failures: int
    next_register_retry_ts: float
    last_detect_ok: bool | None
    last_detect_ts: float | None


_STATUS: dict[str, object] = {
    "enabled": False,
    "running": False,
    "server_url": "",
    "device_name": "RelayTV",
    "device_id": "",
    "client_name": "RelayTV",
    "client_version": "1.0",
    "heartbeat_sec": 5,
    "server_type": "jellyfin",
    "server_product_name": "",
    "last_detect_ts": None,
    "last_detect_ok": None,
    "last_detect_error": None,
    "api_key_configured": False,
    "auth_mode": "user_login",
    "connected": False,
    "last_heartbeat_ts": None,
    "last_command": None,
    "last_error": None,
    "last_register_ts": None,
    "last_register_ok": None,
    "last_register_error": None,
    "last_register_reason": None,
    "last_progress_ts": None,
    "last_progress_ok": None,
    "last_progress_error": None,
    "last_stopped_ts": None,
    "last_stopped_ok": None,
    "last_stopped_error": None,
    "last_playing_ts": None,
    "last_playing_ok": None,
    "last_playing_error": None,
    "last_user_watch_sync_ts": None,
    "last_user_watch_sync_ok": None,
    "last_user_watch_sync_error": None,
    "register_retry_failures": 0,
    "next_register_retry_ts": None,
    "last_register_backoff_sec": 0.0,
    # None until a session readback has been attempted; see _verify_registration.
    "media_control_verified": None,
    "auth_user_configured": False,
    # Half-filled login: enough to withhold the API key, not enough to sign in.
    "auth_user_partial": False,
    "authenticated": False,
    "auth_user": "",
    "auth_user_id": "",
    "auth_session_id": "",
    "catalog_user_id": "",
    "catalog_user_source": "none",
    # The configured preferred id when it is not a usable server user id.
    "catalog_user_id_rejected": "",
    "last_auth_ts": None,
    "last_auth_ok": None,
    "last_auth_error": None,
    "catalog_last_ok_ts": None,
    "catalog_last_error": None,
    "progress_success_count": 0,
    "progress_failure_count": 0,
    "stopped_success_count": 0,
    "stopped_failure_count": 0,
    "stopped_suppressed_count": 0,
    "last_progress_latency_ms": None,
    "last_stopped_latency_ms": None,
}

_API_KEY: str = ""
_AUTH_MODE: str = "user_login"
_AUTH_USERNAME: str = ""
_AUTH_PASSWORD: str = ""
_ACCESS_TOKEN: str = ""
_AUTH_USER_ID: str = ""
_AUTH_SESSION_ID: str = ""
# The current heartbeat generation's stop flag. Replaced, never reused: see
# _start_worker. Starts set so a stop before any start is a no-op.
_STOP_EVENT = threading.Event()
_STOP_EVENT.set()
_THREAD: threading.Thread | None = None
_PROGRESS_PROVIDER = None
_ATTRIBUTION_STATUS_PROVIDER = None
_USER_PROGRESS_HOOK = None
_USER_PROGRESS_CONTEXT_PROVIDER = None
_COMMAND_SINK = None
_REGISTER_RETRY_FAILURES = 0
_NEXT_REGISTER_RETRY_TS = 0.0
_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[str, tuple[float, object]] = {}
_CATALOG_CACHE_STATS: dict[str, object] = {
    "catalog_cache_hits": 0,
    "catalog_cache_misses": 0,
    "catalog_cache_clears": 0,
    "catalog_cache_last_cleared_ts": None,
    "catalog_cache_last_cleared_reason": None,
}
_USER_ACTIVE_CACHE_LOCK = threading.Lock()
_USER_ACTIVE_CACHE: dict[tuple[str, int, str], tuple[float, bool]] = {}
_USER_ACTIVE_TTL_SEC = 300.0
_USER_ACTIVE_NEG_TTL_SEC = 30.0
_USER_ACTIVE_MAX_ENTRIES = 128
_LAST_STOPPED_SIGNATURE = ""
_LAST_STOPPED_TS = 0.0


def _catalog_ttl_sec(kind: str) -> float:
    if kind == "metadata":
        return max(
            0.0,
            float(
                os.getenv(
                    "RELAYTV_JELLYFIN_METADATA_TTL_SEC",
                    os.getenv("RELAYTV_JELLYFIN_DETAIL_TTL_SEC", "300"),
                )
                or "300"
            ),
        )
    if kind == "detail":
        return max(0.0, float(os.getenv("RELAYTV_JELLYFIN_DETAIL_TTL_SEC", "300") or "300"))
    if kind == "search":
        return max(
            0.0,
            float(
                os.getenv(
                    "RELAYTV_JELLYFIN_SEARCH_TTL_SEC",
                    os.getenv("RELAYTV_JELLYFIN_CATALOG_TTL_SEC", "120"),
                )
                or "120"
            ),
        )
    return max(0.0, float(os.getenv("RELAYTV_JELLYFIN_CATALOG_TTL_SEC", "120") or "120"))


def _catalog_cache_max_entries() -> int:
    try:
        return max(32, int(float(os.getenv("RELAYTV_JELLYFIN_CATALOG_MAX_ENTRIES", "96") or "96")))
    except Exception:
        return 96


def _catalog_cache_get(key: str) -> object | None:
    if _CAST_CATALOG.get():
        key = f"cast:{key}"
    now = time.time()
    with _CATALOG_CACHE_LOCK:
        item = _CATALOG_CACHE.get(key)
        if not item:
            _CATALOG_CACHE_STATS["catalog_cache_misses"] = (
                int(_CATALOG_CACHE_STATS.get("catalog_cache_misses") or 0) + 1
            )
            return None
        expires_at, payload = item
        if expires_at <= now:
            _CATALOG_CACHE.pop(key, None)
            _CATALOG_CACHE_STATS["catalog_cache_misses"] = (
                int(_CATALOG_CACHE_STATS.get("catalog_cache_misses") or 0) + 1
            )
            return None
        _CATALOG_CACHE_STATS["catalog_cache_hits"] = (
            int(_CATALOG_CACHE_STATS.get("catalog_cache_hits") or 0) + 1
        )
        return payload


def _catalog_cache_set(key: str, payload: object, *, epoch: int, ttl_sec: float) -> None:
    if _CAST_CATALOG.get():
        key = f"cast:{key}"
    if ttl_sec <= 0:
        return
    with _CATALOG_CACHE_LOCK:
        # A clear retires reads already in flight, even for the same user/token.
        if epoch != _CATALOG_EPOCH:
            return
        _CATALOG_CACHE[key] = (time.time() + ttl_sec, payload)
        now = time.time()
        for k, (exp, _) in list(_CATALOG_CACHE.items()):
            if exp <= now:
                _CATALOG_CACHE.pop(k, None)
        max_entries = _catalog_cache_max_entries()
        if len(_CATALOG_CACHE) > max_entries:
            # Keep entries with latest expiry first.
            drop_keys = sorted(_CATALOG_CACHE.items(), key=lambda kv: kv[1][0])[
                : len(_CATALOG_CACHE) - max_entries
            ]
            for k, _ in drop_keys:
                _CATALOG_CACHE.pop(k, None)


def _attach_thumb(item: dict[str, object]) -> dict[str, object]:
    try:
        attach_local_thumbnail(item)
    except Exception:
        pass
    return item


def clear_user_active_cache() -> None:
    with _USER_ACTIVE_CACHE_LOCK:
        _USER_ACTIVE_CACHE.clear()


_CATALOG_EPOCH = 0


def catalog_epoch() -> int:
    with _CATALOG_CACHE_LOCK:
        return _CATALOG_EPOCH


def _catalog_cache_clear() -> None:
    global _CATALOG_EPOCH
    with _CATALOG_CACHE_LOCK:
        _CATALOG_EPOCH += 1
        _CATALOG_CACHE.clear()
        _CATALOG_CACHE_STATS["catalog_cache_hits"] = 0
        _CATALOG_CACHE_STATS["catalog_cache_misses"] = 0
    clear_user_active_cache()


def _catalog_cache_reset_stats() -> None:
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE_STATS["catalog_cache_hits"] = 0
        _CATALOG_CACHE_STATS["catalog_cache_misses"] = 0
        _CATALOG_CACHE_STATS["catalog_cache_clears"] = 0
        _CATALOG_CACHE_STATS["catalog_cache_last_cleared_ts"] = None
        _CATALOG_CACHE_STATS["catalog_cache_last_cleared_reason"] = None


def _catalog_cache_stats_snapshot() -> dict[str, object]:
    with _CATALOG_CACHE_LOCK:
        return {
            "catalog_cache_entries": len(_CATALOG_CACHE),
            "catalog_cache_hits": int(_CATALOG_CACHE_STATS.get("catalog_cache_hits") or 0),
            "catalog_cache_misses": int(_CATALOG_CACHE_STATS.get("catalog_cache_misses") or 0),
            "catalog_cache_clears": int(_CATALOG_CACHE_STATS.get("catalog_cache_clears") or 0),
            "catalog_cache_last_cleared_ts": _CATALOG_CACHE_STATS.get(
                "catalog_cache_last_cleared_ts"
            ),
            "catalog_cache_last_cleared_reason": str(
                _CATALOG_CACHE_STATS.get("catalog_cache_last_cleared_reason") or ""
            ),
        }


def _merge_catalog_cache_stats(out: dict[str, object]) -> dict[str, object]:
    cache_stats = _catalog_cache_stats_snapshot()
    out["catalog_cache_hits"] = cache_stats["catalog_cache_hits"]
    out["catalog_cache_misses"] = cache_stats["catalog_cache_misses"]
    out["catalog_cache_clears"] = cache_stats["catalog_cache_clears"]
    out["catalog_cache_last_cleared_ts"] = cache_stats["catalog_cache_last_cleared_ts"]
    out["catalog_cache_last_cleared_reason"] = (
        cache_stats["catalog_cache_last_cleared_reason"] or None
    )
    return out


def _mark_catalog_cache_cleared(*, reason: str) -> None:
    clean_reason = str(reason or "").strip() or "unknown"
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE_STATS["catalog_cache_clears"] = (
            int(_CATALOG_CACHE_STATS.get("catalog_cache_clears") or 0) + 1
        )
        _CATALOG_CACHE_STATS["catalog_cache_last_cleared_ts"] = int(time.time())
        _CATALOG_CACHE_STATS["catalog_cache_last_cleared_reason"] = clean_reason


def _stopped_dedupe_sec() -> float:
    try:
        v = float(os.getenv("RELAYTV_JELLYFIN_STOPPED_DEDUPE_SEC", "2") or "2")
    except Exception:
        v = 2.0
    return max(0.0, v)


def _complete_ratio() -> float:
    try:
        ratio = float(os.getenv("RELAYTV_JELLYFIN_COMPLETE_RATIO", "0.98"))
    except Exception:
        ratio = 0.98
    return min(0.999, max(0.0, ratio))


def _complete_remaining_sec() -> float:
    try:
        sec = float(os.getenv("RELAYTV_JELLYFIN_COMPLETE_REMAINING_SEC", "0"))
    except Exception:
        sec = 0.0
    return max(0.0, sec)


def _stopped_signature(payload: dict[str, object]) -> str:
    try:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    except Exception:
        raw = str(payload)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _stopped_duplicate_suppressed(payload: dict[str, object], now_ts: float) -> bool:
    window = _stopped_dedupe_sec()
    if window <= 0.0:
        return False
    sig = _stopped_signature(payload)
    global _LAST_STOPPED_SIGNATURE, _LAST_STOPPED_TS
    with _LOCK:
        is_dup = (
            bool(_LAST_STOPPED_SIGNATURE)
            and (_LAST_STOPPED_SIGNATURE == sig)
            and ((now_ts - _LAST_STOPPED_TS) <= window)
        )
        if is_dup:
            _STATUS["stopped_suppressed_count"] = (
                int(_STATUS.get("stopped_suppressed_count") or 0) + 1
            )
            return True
        _LAST_STOPPED_SIGNATURE = sig
        _LAST_STOPPED_TS = now_ts
    return False


def _release_stopped_latch(payload: dict[str, object], latched_ts: float) -> None:
    """Forget a stopped report that never reached the server.

    The latch is taken before the POST so two reports in flight together still
    collapse into one, but a failed POST delivered nothing: keeping the latch
    would answer the retry with "duplicate" and strand the server's session.
    """
    global _LAST_STOPPED_SIGNATURE, _LAST_STOPPED_TS
    sig = _stopped_signature(payload)
    with _LOCK:
        # A later report, or a reconnect, may own the latch by now.
        if _LAST_STOPPED_SIGNATURE == sig and _LAST_STOPPED_TS == latched_ts:
            _LAST_STOPPED_SIGNATURE = ""
            _LAST_STOPPED_TS = 0.0


def _mark_catalog_ok() -> None:
    with _LOCK:
        _STATUS["catalog_last_ok_ts"] = int(time.time())
        _STATUS["catalog_last_error"] = None


def _mark_catalog_error(msg: str) -> None:
    text = _sanitize_error_text(msg)
    with _LOCK:
        _STATUS["catalog_last_error"] = text or None


def derive_device_id() -> str:
    """The Jellyfin DeviceId for this install.

    Jellyfin keys sessions, capabilities, and playback history on DeviceId, so
    it has to outlive a rename. ``device_name`` is a display string an operator
    changes at will, which is exactly why RelayTV already persists a stable id
    (``device_identity``) — deriving from the name instead minted a fresh
    Jellyfin session on every rename and left the old one behind as a duplicate
    cast target.

    ``RELAYTV_JELLYFIN_DEVICE_ID`` still pins it for cloned images and tests.
    """
    override = (os.getenv("RELAYTV_JELLYFIN_DEVICE_ID") or "").strip()
    if override:
        return override
    try:
        stable = device_identity.device_id()
    except Exception:
        stable = ""
    if stable:
        return f"relaytv-{stable}"
    # Persistence is best effort in device_identity too; fall back to something
    # deterministic per host rather than inventing a new id on every call.
    return f"relaytv-{platform.node() or 'host'}".strip()


def _read_config() -> dict[str, object]:
    configured_name = ""
    configured_server_type = ""
    configured_auth_mode = ""
    try:
        from .. import state as _state

        s = _state.get_settings() if hasattr(_state, "get_settings") else {}
        configured_name = str((s or {}).get("device_name") or "").strip()
        configured_server_type = str((s or {}).get("jellyfin_server_type") or "").strip().lower()
        configured_auth_mode = str((s or {}).get("jellyfin_auth_mode") or "").strip().lower()
    except Exception:
        configured_name = ""
        configured_server_type = ""
        configured_auth_mode = ""
    server_type = (
        configured_server_type
        or (runtime_config.snapshot().raw("RELAYTV_JELLYFIN_SERVER_TYPE") or "").strip().lower()
    )
    if server_type not in ("jellyfin", "emby"):
        server_type = "jellyfin"
    if configured_auth_mode not in ("shared_api_key", "user_login"):
        configured_auth_mode = (
            "shared_api_key"
            if str(runtime_config.snapshot().raw("RELAYTV_JELLYFIN_API_KEY") or "").strip()
            else "user_login"
        )
    device_name = (
        configured_name
        or (runtime_config.snapshot().raw("RELAYTV_DEVICE_NAME") or "").strip()
        or (runtime_config.snapshot().raw("RELAYTV_JELLYFIN_DEVICE_NAME") or "RelayTV").strip()
        or "RelayTV"
    )
    if len(device_name) > 80:
        device_name = device_name[:80].strip() or "RelayTV"
    return {
        "enabled": runtime_config.snapshot().flag("RELAYTV_JELLYFIN_ENABLED", False),
        "server_url": (runtime_config.snapshot().raw("RELAYTV_JELLYFIN_SERVER_URL") or "").strip(),
        "device_name": device_name,
        "device_id": derive_device_id(),
        "client_name": (
            runtime_config.snapshot().raw("RELAYTV_JELLYFIN_CLIENT_NAME") or device_name
        ).strip()
        or device_name,
        "client_version": (os.getenv("RELAYTV_JELLYFIN_CLIENT_VERSION") or "1.0").strip() or "1.0",
        "heartbeat_sec": max(2, int(float(os.getenv("RELAYTV_JELLYFIN_HEARTBEAT_SEC") or "5"))),
        "server_type": server_type,
        "auth_mode": configured_auth_mode,
    }


def _preferred_catalog_user_id() -> str:
    try:
        from .. import state as _state

        cur = _state.get_settings() if hasattr(_state, "get_settings") else {}
        pref = str((cur or {}).get("jellyfin_user_id") or "").strip()
        if pref:
            return pref
    except Exception:
        pass
    return str(runtime_config.snapshot().raw("RELAYTV_JELLYFIN_USER_ID") or "").strip()


# Jellyfin and Emby user ids are GUIDs, served either bare or dashed.
_USER_ID_RE = re.compile(
    r"\A(?:[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z",
    re.IGNORECASE,
)


def is_server_user_id(value: object) -> bool:
    """True when a value can address a user on the media server."""
    return bool(_USER_ID_RE.match(str(value or "").strip()))


def verify_server_user_active(user_id: str) -> bool:
    """Verify via bounded-TTL ``GET /Users/{uid}`` that a server user exists and is not disabled.

    Cached by ``(server_url, generation, normalized_uid)`` so server switches or
    reconfiguration invalidate entries immediately. Fails closed (returns False)
    on missing credentials, HTTP errors (404/401/403/5xx), disabled policy, or
    transport errors.
    """
    uid = str(user_id or "").strip()
    if not is_server_user_id(uid):
        return False
    context = _request_context()
    if (
        not context.enabled
        or not context.running
        or not context.server_url
        or not context.control_token
    ):
        return False
    uid_norm = uid.replace("-", "").lower()
    cache_key = (context.server_url, context.generation, uid_norm)
    now_mono = time.monotonic()
    with _USER_ACTIVE_CACHE_LOCK:
        cached = _USER_ACTIVE_CACHE.get(cache_key)
        if cached is not None:
            expires_at, verdict = cached
            if expires_at > now_mono:
                return bool(verdict)
            _USER_ACTIVE_CACHE.pop(cache_key, None)

    path = f"/Users/{_urlparse.quote(uid, safe='')}"
    url = _context_url(context, path)
    req = _urlrequest.Request(url, method="GET")
    for key, value in _context_headers(context).items():
        req.add_header(key, value)
    verdict = False
    try:
        timeout = float(os.getenv("RELAYTV_JELLYFIN_PROGRESS_TIMEOUT_SEC", "3") or "3")
    except Exception:
        timeout = 3.0
    try:
        with _open_http(
            req,
            timeout=max(0.5, timeout),
            generation=context.generation,
            token_used=context.control_token,
            invalidate_on_401=False,
        ) as resp:
            raw = (_read_bounded(resp) or b"{}").decode("utf-8", "ignore")
        data = json.loads(raw) if raw.strip() else {}
        if isinstance(data, dict):
            returned_id = str(data.get("Id") or "").strip()
            id_ok = (not returned_id) or (returned_id.replace("-", "").lower() == uid_norm)
            policy = data.get("Policy")
            disabled = isinstance(policy, dict) and bool(policy.get("IsDisabled"))
            verdict = bool(id_ok and not disabled)
    except Exception:
        verdict = False

    if config_generation() == context.generation:
        ttl = _USER_ACTIVE_TTL_SEC if verdict else _USER_ACTIVE_NEG_TTL_SEC
        now_store = time.monotonic()
        with _USER_ACTIVE_CACHE_LOCK:
            _USER_ACTIVE_CACHE[cache_key] = (now_store + ttl, verdict)
            for k, (exp, _) in list(_USER_ACTIVE_CACHE.items()):
                if exp <= now_store or k[1] != context.generation:
                    _USER_ACTIVE_CACHE.pop(k, None)
            if len(_USER_ACTIVE_CACHE) > _USER_ACTIVE_MAX_ENTRIES:
                drop_keys = sorted(_USER_ACTIVE_CACHE.items(), key=lambda kv: kv[1][0])[
                    : len(_USER_ACTIVE_CACHE) - _USER_ACTIVE_MAX_ENTRIES
                ]
                for k, _ in drop_keys:
                    _USER_ACTIVE_CACHE.pop(k, None)
    return verdict


def _effective_catalog_user(
    st: dict[str, object], *, preferred: str | None = None
) -> tuple[str, str, str]:
    """Resolve the catalog profile, and report a preferred id we had to ignore.

    The settings field wants a server user *id*, but a username is the easy
    thing to type there. A username routes every user-scoped catalog request to
    ``/Users/<name>/Items``, which the server rejects; browsing then silently
    falls back to the unscoped endpoint and loses resume points and watched
    state. Ignoring an unusable value keeps the authenticated profile working,
    and the third element carries the rejected text so status can say why.
    """
    if preferred is None:
        preferred = _preferred_catalog_user_id()
    rejected = ""
    if preferred:
        if is_server_user_id(preferred):
            return preferred, "preferred", ""
        rejected = preferred
    authenticated = str(st.get("auth_user_id") or "").strip()
    if authenticated:
        return authenticated, "authenticated", rejected
    return "", "none", rejected


def start() -> None:
    with _control_socket_suspended():
        _start_locked()
    # Launch the worker after _control_socket_suspended() finishes advancing
    # _CONFIG_GENERATION so its initial authentication is not discarded with
    # reason=config_changed on startup.
    _start_worker()
    if _env_bool("RELAYTV_JELLYFIN_AUTO_REGISTER", False):
        try:
            register_receiver_once()
        except Exception:
            pass


def _start_locked() -> None:
    """Initialize Jellyfin receiver runtime state (network wiring added later)."""
    global \
        _API_KEY, \
        _AUTH_MODE, \
        _AUTH_USERNAME, \
        _AUTH_PASSWORD, \
        _ACCESS_TOKEN, \
        _AUTH_USER_ID, \
        _AUTH_SESSION_ID
    cfg = _read_config()
    global \
        _REGISTER_RETRY_FAILURES, \
        _NEXT_REGISTER_RETRY_TS, \
        _LAST_STOPPED_SIGNATURE, \
        _LAST_STOPPED_TS
    with _LOCK:
        _STATUS["enabled"] = bool(cfg["enabled"])
        _STATUS["server_url"] = str(cfg["server_url"])
        _STATUS["device_name"] = str(cfg["device_name"])
        _STATUS["device_id"] = str(cfg["device_id"])
        _STATUS["client_name"] = str(cfg["client_name"])
        _STATUS["client_version"] = str(cfg["client_version"])
        _STATUS["heartbeat_sec"] = int(cfg["heartbeat_sec"])
        _STATUS["server_type"] = str(cfg["server_type"])
        _AUTH_MODE = str(cfg["auth_mode"])
        _STATUS["auth_mode"] = _AUTH_MODE
        _API_KEY = (runtime_config.snapshot().raw("RELAYTV_JELLYFIN_API_KEY") or "").strip()
        _AUTH_USERNAME = (runtime_config.snapshot().raw("RELAYTV_JELLYFIN_USERNAME") or "").strip()
        _AUTH_PASSWORD = (runtime_config.snapshot().raw("RELAYTV_JELLYFIN_PASSWORD") or "").strip()
        _ACCESS_TOKEN = ""
        _AUTH_USER_ID = ""
        _AUTH_SESSION_ID = ""
        _STATUS["api_key_configured"] = bool(_API_KEY)
        _STATUS["auth_user_configured"] = bool(_AUTH_USERNAME and _AUTH_PASSWORD)
        _STATUS["auth_user_partial"] = bool(
            (_AUTH_USERNAME or _AUTH_PASSWORD) and not (_AUTH_USERNAME and _AUTH_PASSWORD)
        )
        _STATUS["authenticated"] = False
        _STATUS["auth_user"] = _AUTH_USERNAME
        _STATUS["auth_user_id"] = ""
        _STATUS["auth_session_id"] = ""
        _STATUS["last_auth_ts"] = None
        _STATUS["last_auth_ok"] = None
        _STATUS["last_auth_error"] = None
        _STATUS["catalog_last_ok_ts"] = None
        _STATUS["catalog_last_error"] = None
        _STATUS["progress_success_count"] = 0
        _STATUS["progress_failure_count"] = 0
        _STATUS["stopped_success_count"] = 0
        _STATUS["stopped_failure_count"] = 0
        _STATUS["stopped_suppressed_count"] = 0
        _STATUS["last_progress_latency_ms"] = None
        _STATUS["last_stopped_latency_ms"] = None
        _STATUS["running"] = bool(cfg["enabled"])
        _STATUS["connected"] = False
        _STATUS["last_error"] = None
        _STATUS["last_command"] = None
        _STATUS["last_heartbeat_ts"] = int(time.time()) if bool(cfg["enabled"]) else None
        _STATUS["last_register_ts"] = None
        _STATUS["last_register_ok"] = None
        _STATUS["last_register_error"] = None
        _STATUS["last_progress_ts"] = None
        _STATUS["last_progress_ok"] = None
        _STATUS["last_progress_error"] = None
        _STATUS["last_stopped_ts"] = None
        _STATUS["last_stopped_ok"] = None
        _STATUS["last_stopped_error"] = None
        _STATUS["last_user_watch_sync_ts"] = None
        _STATUS["last_user_watch_sync_ok"] = None
        _STATUS["last_user_watch_sync_error"] = None
        _STATUS["register_retry_failures"] = 0
        _STATUS["next_register_retry_ts"] = None
        _STATUS["last_register_backoff_sec"] = 0.0
        _STATUS["media_control_verified"] = None
        _REGISTER_RETRY_FAILURES = 0
        _NEXT_REGISTER_RETRY_TS = 0.0
        _LAST_STOPPED_SIGNATURE = ""
        _LAST_STOPPED_TS = 0.0
    _catalog_cache_reset_stats()
    _catalog_cache_clear()


def stop() -> None:
    # Shutting down is a configuration transaction like any other. _stop_worker
    # gives the heartbeat one second to notice; a heartbeat parked in a network
    # call outlives that, and it only has to reach ensure_running() once while
    # ``running`` is still true to leave behind a socket that nothing retires.
    # ``running`` therefore goes false before the suspension lifts.
    with _control_socket_suspended():
        _stop_worker()
        with _LOCK:
            _STATUS["running"] = False
            _STATUS["connected"] = False


def mark_command(name: str) -> None:
    with _LOCK:
        _STATUS["last_command"] = str(name or "").strip() or None


def mark_error(msg: str) -> None:
    with _LOCK:
        _STATUS["last_error"] = _sanitize_error_text(msg) or None


def mark_heartbeat() -> None:
    with _LOCK:
        _STATUS["last_heartbeat_ts"] = int(time.time())
        _STATUS["connected"] = bool(_STATUS.get("running"))


def _status_with_sync_health(
    raw: dict[str, object],
    *,
    catalog_cache_snapshot: dict[str, object] | None = None,
) -> dict[str, object]:
    out = dict(raw)
    now_ts = int(time.time())
    auth_mode = str(out.get("auth_mode") or "user_login")
    if auth_mode == "shared_api_key" and bool(out.get("api_key_configured")):
        out["control_auth_source"] = "api_key"
        out["cast_target_scope"] = "shared"
    elif auth_mode == "user_login" and bool(out.get("authenticated")):
        out["control_auth_source"] = "user_session"
        out["cast_target_scope"] = "user_scoped"
    else:
        out["control_auth_source"] = "none"
        out["cast_target_scope"] = "unavailable"
    if bool(out.get("authenticated")):
        out["catalog_auth_source"] = "user_session"
    elif (
        auth_mode == "shared_api_key"
        and bool(out.get("api_key_configured"))
        # A configured client login owns catalog reads even before it succeeds,
        # and a half-filled one must not silently fall back to an
        # administrator-level API key either.
        and not bool(out.get("auth_user_configured"))
        and not bool(out.get("auth_user_partial"))
    ):
        out["catalog_auth_source"] = "api_key"
    else:
        out["catalog_auth_source"] = "none"
    out["catalog_ready"] = bool(
        out.get("enabled")
        and out.get("running")
        and str(out.get("server_url") or "").strip()
        and out.get("catalog_auth_source") != "none"
    )
    catalog_user_id, catalog_user_source, rejected_user_id = _effective_catalog_user(raw)
    out["catalog_user_id"] = catalog_user_id
    out["catalog_user_source"] = catalog_user_source
    out["catalog_user_id_rejected"] = rejected_user_id
    cache_stats = (
        catalog_cache_snapshot
        if catalog_cache_snapshot is not None
        else _catalog_cache_stats_snapshot()
    )
    out["catalog_cache_entries"] = int(cache_stats.get("catalog_cache_entries") or 0)
    out["catalog_cache_hits"] = int(cache_stats.get("catalog_cache_hits") or 0)
    out["catalog_cache_misses"] = int(cache_stats.get("catalog_cache_misses") or 0)
    out["catalog_cache_max_entries"] = _catalog_cache_max_entries()
    out["catalog_ttl_home_sec"] = _catalog_ttl_sec("home")
    out["catalog_ttl_search_sec"] = _catalog_ttl_sec("search")
    out["catalog_ttl_detail_sec"] = _catalog_ttl_sec("detail")
    out["catalog_ttl_metadata_sec"] = _catalog_ttl_sec("metadata")
    out["catalog_cache_clears"] = int(cache_stats.get("catalog_cache_clears") or 0)
    out["catalog_cache_last_cleared_ts"] = cache_stats.get("catalog_cache_last_cleared_ts")
    out["catalog_cache_last_cleared_reason"] = str(
        cache_stats.get("catalog_cache_last_cleared_reason") or ""
    )
    out["stopped_dedupe_window_sec"] = _stopped_dedupe_sec()
    out["stopped_dedupe_enabled"] = bool(_stopped_dedupe_sec() > 0.0)
    out["complete_ratio"] = _complete_ratio()
    out["complete_remaining_sec"] = _complete_remaining_sec()
    out["cast_watch_attribution_mode"] = normalize_jellyfin_cast_watch_attribution(
        runtime_config.snapshot().raw("RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION")
    )
    out["last_user_watch_sync_ok"] = raw.get("last_user_watch_sync_ok")
    progress_ts = int(out.get("last_progress_ts") or 0)
    stopped_ts = int(out.get("last_stopped_ts") or 0)
    register_ts = int(out.get("last_register_ts") or 0)
    auth_ts = int(out.get("last_auth_ts") or 0)
    last_sync_ts = max(progress_ts, stopped_ts)
    out["last_sync_ts"] = last_sync_ts or None
    out["last_sync_age_sec"] = (now_ts - last_sync_ts) if last_sync_ts > 0 else None

    if not bool(out.get("enabled")) or not bool(out.get("running")):
        out["sync_health"] = "disabled"
        out["sync_health_reason"] = "integration_disabled"
        return out

    if bool(out.get("connected")) and bool(out.get("last_register_ok")):
        out["sync_health"] = "ok"
        out["sync_health_reason"] = "connected"
        return out

    if bool(out.get("last_progress_ok")) is False:
        out["sync_health"] = "error"
        out["sync_health_reason"] = "progress_failed"
        return out
    if bool(out.get("last_stopped_ok")) is False:
        out["sync_health"] = "error"
        out["sync_health_reason"] = "stopped_failed"
        return out
    if bool(out.get("last_register_ok")) is False:
        out["sync_health"] = "error"
        out["sync_health_reason"] = "register_failed"
        return out
    if (
        auth_mode == "user_login"
        and bool(out.get("auth_user_configured"))
        and bool(out.get("last_auth_ok")) is False
    ):
        out["sync_health"] = "error"
        out["sync_health_reason"] = "auth_failed"
        return out

    if auth_mode == "user_login" and auth_ts == 0 and bool(out.get("auth_user_configured")):
        out["sync_health"] = "degraded"
        out["sync_health_reason"] = "awaiting_auth"
        return out
    if bool(out.get("auth_user_partial")):
        # Half a login cannot sign in, and it still withholds the API key from
        # catalog reads. Browsing is down and the cause is a blank field, so say
        # so rather than leaving the screen to report a healthy connection.
        out["sync_health"] = "degraded"
        out["sync_health_reason"] = "client_login_incomplete"
        return out
    active_credential = (
        bool(out.get("api_key_configured"))
        if auth_mode == "shared_api_key"
        else bool(out.get("authenticated"))
    )
    if register_ts == 0 and active_credential:
        out["sync_health"] = "degraded"
        out["sync_health_reason"] = "awaiting_register"
        return out
    if last_sync_ts == 0:
        out["sync_health"] = "degraded"
        out["sync_health_reason"] = "awaiting_sync"
        return out

    out["sync_health"] = "degraded"
    out["sync_health_reason"] = "disconnected"
    return out


_STATUS_ATTRIBUTION_GUARD = threading.local()


def configured_server_url() -> str:
    """Return the active configured primary server URL without running status().

    Non-reentrant and lock-safe: reads only ``_STATUS["enabled"]`` and
    ``_STATUS["server_url"]`` under ``_LOCK`` so callers inside or adjacent to
    ``status()`` never re-enter ``status()`` or trigger attribution/player probes.
    """
    with _LOCK:
        if not bool(_STATUS.get("enabled")):
            return ""
        return str(_STATUS.get("server_url") or "").strip()


def attribution_runtime_state() -> dict[str, object]:
    """Return lightweight lock-safe receiver state for watch attribution without status()."""
    with _LOCK:
        return {
            key: _STATUS.get(key)
            for key in ("enabled", "server_url", "auth_mode", "api_key_configured")
        }


def status() -> dict[str, object]:
    with _LOCK:
        raw = dict(_STATUS)
    # Snapshot catalog cache stats outside _LOCK so _LOCK and
    # _CATALOG_CACHE_LOCK never nest in either direction.
    out = _status_with_sync_health(raw, catalog_cache_snapshot=_catalog_cache_stats_snapshot())
    # Merged outside the lock: the socket module and attribution provider read
    # this status, so holding ours while calling into them would invite deadlock.
    out = _with_control_socket_status(out)
    attributed = False
    provider = _ATTRIBUTION_STATUS_PROVIDER
    if callable(provider) and not getattr(_STATUS_ATTRIBUTION_GUARD, "active", False):
        _STATUS_ATTRIBUTION_GUARD.active = True
        try:
            attributed = bool(provider(out))
        except TypeError:
            try:
                attributed = bool(provider())
            except Exception:
                attributed = False
        except Exception:
            attributed = False
        finally:
            _STATUS_ATTRIBUTION_GUARD.active = False
    out["active_cast_user_attributed"] = attributed
    return out


def _with_control_socket_status(out: dict[str, object]) -> dict[str, object]:
    ws = _control_socket_status()
    out["ws_enabled"] = bool(ws.get("enabled")) if ws else False
    out["ws_available"] = bool(ws.get("available")) if ws else False
    out["ws_connected"] = bool(ws.get("connected")) if ws else False
    out["ws_last_connect_ts"] = ws.get("last_connect_ts") if ws else None
    out["ws_last_error"] = ws.get("last_error") if ws else None
    out["ws_reconnects"] = int(ws.get("reconnects") or 0) if ws else 0
    out["ws_keepalive_sec"] = ws.get("keepalive_sec") if ws else None
    out["ws_commands_received"] = int(ws.get("commands_received") or 0) if ws else 0
    out["ws_commands_dropped"] = int(ws.get("commands_dropped") or 0) if ws else 0
    # The one field that answers "can I cast to this device?": the server only
    # offers a session that advertises media control *and* holds a live socket.
    out["cast_target_ready"] = bool(out.get("media_control_verified")) and bool(
        out.get("ws_connected")
    )
    return out


def detect_server_type(server_url: str, *, timeout_sec: float = 3.0) -> dict[str, object]:
    """Classify a media server as jellyfin or emby via /System/Info/Public.

    The endpoint is unauthenticated on both products. Jellyfin reports
    ProductName "Jellyfin Server" and modern Emby reports "Emby Server";
    Emby 3.5.x omits the field entirely, so a valid system-info payload
    without a recognizable ProductName counts as Emby.
    """
    base = str(server_url or "").strip().rstrip("/")
    if not base:
        return {
            "ok": False,
            "server_type": "",
            "product_name": "",
            "version": "",
            "error": "no_server_url",
        }
    req = _urlrequest.Request(f"{base}/System/Info/Public", method="GET")
    try:
        with _open_http(
            req,
            timeout=max(0.5, float(timeout_sec)),
            invalidate_on_401=False,
        ) as resp:
            raw = (_read_bounded(resp) or b"{}").decode("utf-8", "ignore")
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise RuntimeError("system info response is not an object")
        product = str(data.get("ProductName") or "").strip()
        version = str(data.get("Version") or "").strip()
        lowered = product.lower()
        if "jellyfin" in lowered:
            server_type = "jellyfin"
        elif "emby" in lowered:
            server_type = "emby"
        elif not product and (version or str(data.get("Id") or "").strip()):
            server_type = "emby"
        else:
            raise RuntimeError("system info response has no recognizable product")
        return {
            "ok": True,
            "server_type": server_type,
            "product_name": product,
            "version": version,
            "error": None,
        }
    except Exception as e:
        return {
            "ok": False,
            "server_type": "",
            "product_name": "",
            "version": "",
            "error": _format_http_error(e),
        }


def _persist_server_type(
    server_type: str, product_name: str = "", *, generation: int | None = None
) -> None:
    st = str(server_type or "").strip().lower()
    if st not in ("jellyfin", "emby"):
        return
    changed = False

    def _apply() -> None:
        nonlocal changed
        changed = _STATUS.get("server_type") != st
        _STATUS["server_type"] = st
        if product_name:
            _STATUS["server_product_name"] = str(product_name)
        elif changed:
            _STATUS["server_product_name"] = ""

    gen = config_generation() if generation is None else int(generation)
    # Status and durable settings are one short commit. A configuration
    # transaction must not land between them and let a retired detection result
    # persist after its in-memory write was accepted.
    with _TRANSACTION:
        if not _publish(gen, _apply):
            return
        if not changed:
            return
        try:
            runtime_config.set_value("RELAYTV_JELLYFIN_SERVER_TYPE", st)
        except Exception:
            pass
        try:
            from .. import state as _state

            if hasattr(_state, "update_settings"):
                _state.update_settings({"jellyfin_server_type": st})
        except Exception:
            pass


def set_server_type(server_type: str) -> dict[str, object]:
    """Apply an operator-selected server type to the live receiver."""
    st = str(server_type or "").strip().lower()
    if st not in ("jellyfin", "emby"):
        raise ValueError("server_type must be jellyfin or emby")
    with _configuration_transaction(suspend_socket=False):
        _persist_server_type(st, generation=config_generation())
    return status()


def _advance_config_generation() -> None:
    global _CONFIG_GENERATION
    with _LOCK:
        _CONFIG_GENERATION += 1


def config_generation() -> int:
    with _LOCK:
        return int(_CONFIG_GENERATION)


def _config_generation_current(generation: int) -> bool:
    """Whether the configuration this work started under is still installed."""
    with _LOCK:
        return int(_CONFIG_GENERATION) == int(generation)


def _request_context() -> _RequestContext:
    """Never take the settings lock while holding the receiver lock."""
    while True:
        with _LOCK:
            generation = _CONFIG_GENERATION
        preferred = _preferred_catalog_user_id()
        with _LOCK:
            # A server switch during the settings read retires the profile too.
            if generation != _CONFIG_GENERATION:
                continue
            detect_ts = _STATUS.get("last_detect_ts")
            catalog_user_id, _source, _rejected = _effective_catalog_user(_STATUS, preferred=preferred)
            return _RequestContext(
                generation=int(_CONFIG_GENERATION),
                enabled=bool(_STATUS.get("enabled")),
                running=bool(_STATUS.get("running")),
                server_url=str(_STATUS.get("server_url") or "").strip().rstrip("/"),
                device_id=str(_STATUS.get("device_id") or "").strip(),
                device_name=str(_STATUS.get("device_name") or "RelayTV"),
                client_name=str(_STATUS.get("client_name") or "RelayTV"),
                client_version=str(_STATUS.get("client_version") or "1.0"),
                username=str(_AUTH_USERNAME or ""),
                password=str(_AUTH_PASSWORD or ""),
                auth_mode=str(_AUTH_MODE or "user_login"),
                control_token=str(_API_KEY if _AUTH_MODE == "shared_api_key" else _ACCESS_TOKEN),
                catalog_token=_catalog_token_locked(),
                catalog_user_id=catalog_user_id,
                authenticated=bool(_STATUS.get("authenticated")),
                connected=bool(_STATUS.get("connected")),
                last_register_ok=_STATUS.get("last_register_ok")
                if isinstance(_STATUS.get("last_register_ok"), bool)
                else None,
                register_retry_failures=int(_REGISTER_RETRY_FAILURES or 0),
                next_register_retry_ts=float(_NEXT_REGISTER_RETRY_TS or 0.0),
                last_detect_ok=_STATUS.get("last_detect_ok")
                if isinstance(_STATUS.get("last_detect_ok"), bool)
                else None,
                last_detect_ts=float(detect_ts) if isinstance(detect_ts, (int, float)) else None,
            )


def _publish(generation: int, apply) -> bool:
    """Apply a status mutation only if the configuration has not moved on.

    The check and the write share one acquisition of ``_LOCK`` so a transaction
    cannot slip between them. ``apply`` runs with the lock held and must not
    re-acquire it.
    """
    with _LOCK:
        if int(_CONFIG_GENERATION) != int(generation):
            return False
        apply()
        return True


def _run_detection(server_url: str, *, generation: int | None = None) -> dict[str, object]:
    """Probe a server's identity and publish the result, if it is still ours.

    The probe takes seconds. If settings changed while it was in flight it is
    describing a server this device no longer points at, and publishing would
    leave the new URL labelled with the old server's identity. The generation
    is captured by the caller where the URL came from, so the two cannot
    disagree.
    """
    gen = int(generation) if generation is not None else config_generation()
    result = detect_server_type(server_url)

    def _apply() -> None:
        _STATUS["last_detect_ts"] = int(time.time())
        _STATUS["last_detect_ok"] = bool(result.get("ok"))
        _STATUS["last_detect_error"] = result.get("error")

    with _TRANSACTION:
        if not _publish(gen, _apply):
            logger.info("jellyfin_detect_discarded reason=config_changed")
            return {"ok": False, "reason": "config_changed"}
        if result.get("ok"):
            _persist_server_type(
                str(result.get("server_type") or ""),
                str(result.get("product_name") or ""),
                generation=gen,
            )
    return result


def _maybe_retry_detection() -> None:
    """Re-probe from the worker when detection hasn't succeeded yet.

    Only once the server is provably reachable (auth or register worked),
    and at most every 300s, so an endpoint hidden by a proxy doesn't get
    hammered on every heartbeat.
    """
    context = _request_context()
    if not context.enabled or not context.running:
        return
    if context.last_detect_ok is True:
        return
    if not (context.authenticated or context.last_register_ok is True):
        return
    if context.last_detect_ts and (time.time() - context.last_detect_ts) < 300.0:
        return
    if not context.server_url:
        return
    _run_detection(context.server_url, generation=context.generation)


def connect(
    *,
    server_url: str,
    api_key: str | None = None,
    auth_mode: str | None = None,
    device_name: str | None = None,
    heartbeat_sec: int | None = None,
) -> dict[str, object]:
    """Configure and enable Jellyfin receiver runtime."""
    global _API_KEY, _AUTH_USERNAME, _AUTH_PASSWORD, _ACCESS_TOKEN, _AUTH_USER_ID, _AUTH_SESSION_ID
    global \
        _REGISTER_RETRY_FAILURES, \
        _NEXT_REGISTER_RETRY_TS, \
        _LAST_STOPPED_SIGNATURE, \
        _LAST_STOPPED_TS
    # The whole swap runs with the socket suspended: it belongs to the outgoing
    # server, a command arriving on it after the config change would execute
    # against the new server's state, and server-type detection alone can take
    # three seconds. Suspending rather than merely stopping also keeps the
    # heartbeat from reopening it to the old server mid-transaction.
    with _control_socket_suspended():
        return _connect_locked(
            server_url=server_url,
            api_key=api_key,
            auth_mode=auth_mode,
            device_name=device_name,
            heartbeat_sec=heartbeat_sec,
        )


def _connect_locked(
    *,
    server_url: str,
    api_key: str | None,
    auth_mode: str | None,
    device_name: str | None,
    heartbeat_sec: int | None,
) -> dict[str, object]:
    global \
        _API_KEY, \
        _AUTH_MODE, \
        _AUTH_USERNAME, \
        _AUTH_PASSWORD, \
        _ACCESS_TOKEN, \
        _AUTH_USER_ID, \
        _AUTH_SESSION_ID
    global \
        _REGISTER_RETRY_FAILURES, \
        _NEXT_REGISTER_RETRY_TS, \
        _LAST_STOPPED_SIGNATURE, \
        _LAST_STOPPED_TS
    next_server_url = _validate_receiver_server_url(server_url)
    cfg_snapshot = runtime_config.snapshot()
    cfg_server_url = (cfg_snapshot.raw("RELAYTV_JELLYFIN_SERVER_URL") or "").strip()
    next_origin = _origin_key(next_server_url)
    cfg_origin = _origin_key(cfg_server_url)
    with _LOCK:
        prev_origin = _origin_key(_STATUS.get("server_url"))
        origin_changed = bool(
            next_origin
            and (
                (prev_origin is not None and prev_origin != next_origin)
                or (cfg_origin is not None and cfg_origin != next_origin)
            )
        )
        _STATUS["enabled"] = True
        _STATUS["running"] = True
        _STATUS["server_url"] = next_server_url
        if device_name is not None:
            _STATUS["device_name"] = str(device_name or "").strip() or "RelayTV"
            _STATUS["client_name"] = str(_STATUS["device_name"])
            _STATUS["device_id"] = derive_device_id()
        if heartbeat_sec is not None:
            _STATUS["heartbeat_sec"] = max(2, int(heartbeat_sec))
        if api_key is not None:
            _API_KEY = str(api_key or "").strip()
        elif origin_changed:
            _API_KEY = ""
        selected_mode = str(auth_mode or "").strip().lower()
        if not selected_mode and api_key is not None:
            selected_mode = "shared_api_key" if _API_KEY else "user_login"
        if not selected_mode:
            selected_mode = str(_AUTH_MODE or "").strip().lower()
        if selected_mode not in ("shared_api_key", "user_login"):
            selected_mode = "shared_api_key" if _API_KEY else "user_login"
        _AUTH_MODE = selected_mode
        _STATUS["auth_mode"] = _AUTH_MODE
        if origin_changed and (cfg_origin is None or cfg_origin != next_origin):
            _AUTH_USERNAME = ""
            _AUTH_PASSWORD = ""
        else:
            _AUTH_USERNAME = (cfg_snapshot.raw("RELAYTV_JELLYFIN_USERNAME") or "").strip()
            _AUTH_PASSWORD = (cfg_snapshot.raw("RELAYTV_JELLYFIN_PASSWORD") or "").strip()
        _ACCESS_TOKEN = ""
        _AUTH_USER_ID = ""
        _AUTH_SESSION_ID = ""
        _STATUS["api_key_configured"] = bool(_API_KEY)
        _STATUS["auth_user_configured"] = bool(_AUTH_USERNAME and _AUTH_PASSWORD)
        _STATUS["auth_user_partial"] = bool(
            (_AUTH_USERNAME or _AUTH_PASSWORD) and not (_AUTH_USERNAME and _AUTH_PASSWORD)
        )
        _STATUS["authenticated"] = False
        _STATUS["auth_user"] = _AUTH_USERNAME
        _STATUS["auth_user_id"] = ""
        _STATUS["auth_session_id"] = ""
        _STATUS["last_auth_ts"] = None
        _STATUS["last_auth_ok"] = None
        _STATUS["last_auth_error"] = None
        _STATUS["catalog_last_ok_ts"] = None
        _STATUS["catalog_last_error"] = None
        _STATUS["progress_success_count"] = 0
        _STATUS["progress_failure_count"] = 0
        _STATUS["stopped_success_count"] = 0
        _STATUS["stopped_failure_count"] = 0
        _STATUS["stopped_suppressed_count"] = 0
        _STATUS["last_progress_latency_ms"] = None
        _STATUS["last_stopped_latency_ms"] = None
        _STATUS["connected"] = bool(_STATUS["server_url"])
        _STATUS["last_error"] = None
        _STATUS["last_heartbeat_ts"] = int(time.time())
        _STATUS["register_retry_failures"] = 0
        _STATUS["next_register_retry_ts"] = None
        _STATUS["last_register_backoff_sec"] = 0.0
        _STATUS["media_control_verified"] = None
        _STATUS["last_stopped_ts"] = None
        _STATUS["last_stopped_ok"] = None
        _STATUS["last_stopped_error"] = None
        _STATUS["last_user_watch_sync_ts"] = None
        _STATUS["last_user_watch_sync_ok"] = None
        _STATUS["last_user_watch_sync_error"] = None
        _REGISTER_RETRY_FAILURES = 0
        _NEXT_REGISTER_RETRY_TS = 0.0
        _LAST_STOPPED_SIGNATURE = ""
        _LAST_STOPPED_TS = 0.0
    _catalog_cache_reset_stats()
    _catalog_cache_clear()
    if str(server_url or "").strip():
        try:
            _run_detection(str(server_url or "").strip())
        except Exception:
            pass
    with _LOCK:
        out = dict(_STATUS)
    _merge_catalog_cache_stats(out)
    _start_worker()
    if _env_bool("RELAYTV_JELLYFIN_AUTO_REGISTER", False):
        try:
            register_receiver_once()
        except Exception:
            pass
    return out


def disconnect() -> dict[str, object]:
    # The whole teardown is one transaction. A heartbeat still inside a network
    # call survives _stop_worker's one-second join, and if it reaches
    # ensure_running() before ``running`` goes false it opens a replacement
    # socket — one that stays connected forever, because the heartbeat that
    # would have retired it is already stopped.
    with _control_socket_suspended():
        return _disconnect_locked()


def _disconnect_locked() -> dict[str, object]:
    global \
        _REGISTER_RETRY_FAILURES, \
        _NEXT_REGISTER_RETRY_TS, \
        _ACCESS_TOKEN, \
        _AUTH_USER_ID, \
        _AUTH_SESSION_ID
    global _LAST_STOPPED_SIGNATURE, _LAST_STOPPED_TS
    _stop_worker()
    with _LOCK:
        _STATUS["enabled"] = False
        _STATUS["running"] = False
        _STATUS["connected"] = False
        _STATUS["last_command"] = None
        _STATUS["last_error"] = None
        _STATUS["authenticated"] = False
        _STATUS["auth_user_id"] = ""
        _STATUS["auth_session_id"] = ""
        _STATUS["register_retry_failures"] = 0
        _STATUS["next_register_retry_ts"] = None
        _STATUS["last_register_backoff_sec"] = 0.0
        _STATUS["media_control_verified"] = None
        _ACCESS_TOKEN = ""
        _AUTH_USER_ID = ""
        _AUTH_SESSION_ID = ""
        _REGISTER_RETRY_FAILURES = 0
        _NEXT_REGISTER_RETRY_TS = 0.0
        _LAST_STOPPED_SIGNATURE = ""
        _LAST_STOPPED_TS = 0.0
        out = dict(_STATUS)
    _catalog_cache_clear()
    _merge_catalog_cache_stats(out)
    return out


def set_device_identity(name: str) -> dict[str, object]:
    """Update runtime device/client display name for Jellyfin presence."""
    # Same transaction discipline as connect(): the token is dropped here, so
    # the socket must not be reopened against the old one mid-change.
    with _control_socket_suspended():
        return _set_device_identity_locked(name)


def _set_device_identity_locked(name: str) -> dict[str, object]:
    clean = str(name or "").strip() or "RelayTV"
    if len(clean) > 80:
        clean = clean[:80].strip() or "RelayTV"
    with _LOCK:
        _STATUS["device_name"] = clean
        _STATUS["client_name"] = clean
        _STATUS["device_id"] = derive_device_id()
        # Identity changed, drop session token and force fresh auth/register.
        global _ACCESS_TOKEN, _AUTH_USER_ID, _AUTH_SESSION_ID
        _ACCESS_TOKEN = ""
        _AUTH_USER_ID = ""
        _AUTH_SESSION_ID = ""
        _STATUS["authenticated"] = False
        _STATUS["auth_user_id"] = ""
        _STATUS["auth_session_id"] = ""
        _STATUS["connected"] = False
        _STATUS["last_auth_ok"] = None
        _STATUS["last_register_ok"] = None
        _STATUS["media_control_verified"] = None
    _catalog_cache_clear()
    _clear_register_retry_state()
    return status()


def refresh_catalog_profile() -> dict[str, object]:
    """Clear cached catalog rows/details after profile preference changes."""
    _catalog_cache_clear()
    _mark_catalog_cache_cleared(reason="profile_refresh")
    return status()


def clear_catalog_cache(*, reason: str = "manual") -> dict[str, object]:
    """Clear cached catalog rows/details for operator troubleshooting."""
    _catalog_cache_clear()
    _mark_catalog_cache_cleared(reason=reason)
    return status()


def api_key() -> str:
    """Internal accessor for integration command helpers."""
    with _LOCK:
        return str(_API_KEY or "")


def control_token() -> str:
    """Return the credential selected for the receiver control plane."""
    with _LOCK:
        return str(_API_KEY if _AUTH_MODE == "shared_api_key" else _ACCESS_TOKEN)


def control_socket_identity_headers(
    status_snapshot: dict[str, object] | None = None,
    *,
    token: str | None = None,
) -> dict[str, str]:
    """Identify the cast device during the websocket HTTP handshake.

    The socket URL carries the credential as ``?api_key=``, while this header
    gives Jellyfin the configured display name and the same credential.

    Some Jellyfin builds don't accept the query-string credential at all for
    ``/socket`` ("Token is required", even though the same token works fine
    on every REST endpoint) and only read it from this header's ``Token``
    component - the same header-only quirk already worked around for login
    and catalog requests elsewhere in this module. Both supported auth modes
    carry their selected control credential here so the cast target works on
    those builds as well as servers that accept the query string.
    """
    st = status_snapshot if isinstance(status_snapshot, dict) else status()

    def _component(key: str, fallback: str) -> str:
        value = str(st.get(key) or fallback).strip() or fallback
        # Jellyfin URL-decodes authorization components. Encoding here keeps a
        # display name containing quotes or commas from changing header fields.
        return _urlparse.quote(value, safe="")

    client_name = _component("client_name", "RelayTV")
    device_name = _component("device_name", "RelayTV")
    device_id = _component("device_id", "relaytv")
    client_version = _component("client_version", "1.0")
    auth = (
        f'MediaBrowser Client="{client_name}", '
        f'Device="{device_name}", '
        f'DeviceId="{device_id}", '
        f'Version="{client_version}"'
    )
    if token is None:
        auth_mode = str(st.get("auth_mode") or "").strip().lower()
        with _LOCK:
            resolved_token = str(_API_KEY if auth_mode == "shared_api_key" else _ACCESS_TOKEN).strip()
    else:
        resolved_token = str(token or "").strip()
    safe_token = _safe_emby_header_param(resolved_token)
    if safe_token:
        auth = f'{auth}, Token="{safe_token}"'
    return {"Authorization": auth}


def _catalog_token_locked() -> str:
    """Prefer client credentials; never elevate a pending/failed login to an API key.

    Caller holds _LOCK. API-only configurations retain their existing catalog
    access when no client credentials have been supplied.
    """
    if _CAST_CATALOG.get() and _AUTH_MODE == "shared_api_key":
        return str(_API_KEY or "")
    if _ACCESS_TOKEN or _AUTH_USERNAME or _AUTH_PASSWORD or _AUTH_MODE == "user_login":
        return str(_ACCESS_TOKEN or "")
    return str(_API_KEY or "")


def catalog_token() -> str:
    """Return the client credential for catalog and media work."""
    with _LOCK:
        return _catalog_token_locked()


def _catalog_device_id(context: _RequestContext, token: str) -> str:
    device_id = context.device_id or "relaytv"
    if context.auth_mode == "shared_api_key" and token != context.control_token:
        return f"{device_id}-client"
    return device_id


def session_token() -> str:
    """Return the authenticated login-session token only."""
    with _LOCK:
        return str(_ACCESS_TOKEN or "")


def _is_non_http_scheme_url(raw: str) -> bool:
    parts = _urlparse.urlsplit(raw)
    scheme = (parts.scheme or "").strip().lower()
    if scheme and scheme not in ("http", "https"):
        return True
    if not scheme:
        m = re.search(r"\b([a-z][a-z0-9+.-]*)://", raw, re.IGNORECASE)
        if m and m.group(1).lower() not in ("http", "https"):
            return True
    return False


def extract_item_id_from_url(url: str | None) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(u)
    if parsed_sentinel is not None and parsed_sentinel.get("item_id"):
        return str(parsed_sentinel["item_id"]).strip()
    try:
        if _is_non_http_scheme_url(u):
            return ""
        parts = _urlparse.urlsplit(u)
        q = dict(_urlparse.parse_qsl(parts.query, keep_blank_values=True))
        for key in ("itemId", "ItemId", "item_id", "id", "Id"):
            val = str(q.get(key) or "").strip()
            if val:
                return val
        segs = [s for s in (parts.path or "").split("/") if s]
        for idx, seg in enumerate(segs):
            low = seg.lower()
            if low == "videos" and (idx + 1) < len(segs):
                return str(segs[idx + 1] or "").strip()
            if low == "items" and (idx + 1) < len(segs):
                return str(segs[idx + 1] or "").strip()
    except Exception:
        return ""
    return ""


def _emby_identity_headers(
    *,
    token: str,
    client_name: str,
    device_name: str,
    device_id: str,
    client_version: str,
) -> dict[str, str]:
    """Authentication headers that also carry this client's device identity.

    Jellyfin reads the standard ``Authorization`` header and ignores
    ``X-Emby-Authorization`` when both are present. Sending a token-only
    ``Authorization`` authenticated the request but dropped the DeviceId, so
    every catalog call was filed under one anonymous session named after the
    server instead of this device. Both headers carry the full value.
    """
    tok = _safe_emby_header_param(token)
    safe_client = _safe_emby_header_param(client_name, "RelayTV")
    safe_device = _safe_emby_header_param(device_name, "RelayTV")
    safe_device_id = _safe_emby_header_param(device_id, "relaytv")
    safe_version = _safe_emby_header_param(client_version, "1.0")
    out: dict[str, str] = {}
    if tok:
        out["X-Emby-Token"] = tok
    auth = (
        f'MediaBrowser Client="{safe_client}", '
        f'Device="{safe_device}", '
        f'DeviceId="{safe_device_id}", '
        f'Version="{safe_version}"'
    )
    if tok:
        auth = f'{auth}, Token="{tok}"'
    out["Authorization"] = auth
    out["X-Emby-Authorization"] = auth
    return out


def _build_emby_headers(*, token: str = "") -> dict[str, str]:
    context = _request_context()
    return _emby_identity_headers(
        token=token,
        client_name=context.client_name,
        device_name=context.device_name,
        device_id=_catalog_device_id(context, token),
        client_version=context.client_version,
    )


def _format_item_metadata_record(
    data: dict[str, object],
    *,
    item_id_fallback: str = "",
    base: str,
    token: str,
) -> dict[str, object]:
    iid = str(data.get("Id") or data.get("id") or item_id_fallback or "").strip()
    name = str(data.get("Name") or "").strip()
    item_type = str(data.get("Type") or "").strip().lower()
    series_name = str(data.get("SeriesName") or "").strip()
    season_name = str(data.get("SeasonName") or "").strip()
    try:
        season_num = (
            int(data.get("ParentIndexNumber"))
            if data.get("ParentIndexNumber") is not None
            else None
        )
    except Exception:
        season_num = None
    try:
        episode_num = (
            int(data.get("IndexNumber")) if data.get("IndexNumber") is not None else None
        )
    except Exception:
        episode_num = None
    year = ""
    try:
        py = data.get("ProductionYear")
        if py is not None:
            year = str(int(py))
    except Exception:
        year = ""
    if not year:
        premiere = str(data.get("PremiereDate") or "").strip()
        if len(premiere) >= 4 and premiere[:4].isdigit():
            year = premiere[:4]

    display_title = name
    display_channel = ""
    if item_type == "episode":
        display_title = series_name or name or "Episode"
        ep_parts: list[str] = []
        if season_num is not None and episode_num is not None:
            ep_parts.append(f"S{season_num:02d}E{episode_num:02d}")
        elif episode_num is not None:
            ep_parts.append(f"E{episode_num}")
        if name and name != display_title:
            ep_parts.append(name)
        elif season_name and season_name != display_title:
            ep_parts.append(season_name)
        display_channel = " · ".join([p for p in ep_parts if p])
    elif item_type == "movie":
        display_title = name or "Movie"
        display_channel = f"Movie · {year}" if year else "Movie"
    elif item_type:
        display_title = name or item_type.title()
        display_channel = item_type.title()

    image_tags = data.get("ImageTags") if isinstance(data.get("ImageTags"), dict) else {}
    primary_tag = str(image_tags.get("Primary") or "").strip()
    thumb = f"{base}/Items/{_urlparse.quote(iid)}/Images/Primary" if iid and base else ""
    q: dict[str, str] = {}
    if primary_tag:
        q["tag"] = primary_tag
    if token:
        q["api_key"] = token
    if thumb and q:
        thumb = f"{thumb}?{_urlparse.urlencode(q)}"
    user_data = data.get("UserData") if isinstance(data.get("UserData"), dict) else {}
    pos_ticks = user_data.get("PlaybackPositionTicks")
    try:
        resume = float(pos_ticks) / 10_000_000.0 if pos_ticks is not None else None
    except Exception:
        resume = None
    run_ticks = data.get("RunTimeTicks")
    try:
        duration = float(run_ticks) / 10_000_000.0 if run_ticks is not None else None
    except Exception:
        duration = None
    _audio_streams, _subtitle_streams, audio_language, subtitle_language = (
        _extract_stream_languages(data)
    )
    media_source_id = _extract_media_source_id(data)
    out: dict[str, object] = {
        "item_id": iid,
        "title": display_title,
        "channel": display_channel,
        "thumbnail": thumb,
        "resume_pos": resume,
        "duration": duration,
        "type": item_type,
        "year": year,
        "audio_language": audio_language,
        "subtitle_language": subtitle_language,
    }
    if media_source_id:
        out["media_source_id"] = media_source_id
    return out


def _catalog_token_key(token: str) -> str:
    return hashlib.sha1(token.encode("utf-8", "ignore")).hexdigest()[:12] if token else "-"


def get_item_metadata(
    item_id: str,
    *,
    token_override: str = "",
    server_url_override: str = "",
    user_id_override: str = "",
) -> dict[str, object]:
    iid = str(item_id or "").strip()
    epoch = catalog_epoch()
    context = _request_context()
    base = str(server_url_override or context.server_url or "").strip().rstrip("/")
    if not iid or not base:
        return {}
    same_origin = not server_url_override or _same_server_origin(base, context.server_url)
    token = str(
        token_override or (context.catalog_token if same_origin else "") or ""
    ).strip()
    user_id = str(
        user_id_override or (context.catalog_user_id if same_origin else "") or ""
    ).strip()
    token_key = _catalog_token_key(token)
    cache_key = f"meta:{base}:{user_id}:{iid}:{token_key}"
    cached = _catalog_cache_get(cache_key)
    if isinstance(cached, dict):
        _mark_catalog_ok()
        return _attach_thumb(dict(cached))

    client_name = context.client_name
    device_name = context.device_name
    device_id = _catalog_device_id(context, token)
    client_version = context.client_version

    def _headers() -> dict[str, str]:
        return _emby_identity_headers(
            token=token,
            client_name=client_name,
            device_name=device_name,
            device_id=device_id,
            client_version=client_version,
        )

    urls: list[str] = []
    if user_id:
        urls.append(f"{base}/Users/{_urlparse.quote(user_id)}/Items/{_urlparse.quote(iid)}")
    urls.append(f"{base}/Items/{_urlparse.quote(iid)}")
    last_err = ""
    for url in urls:
        req = _urlrequest.Request(url, method="GET")
        for k, v in _headers().items():
            req.add_header(k, v)
        try:
            with _open_http(
                req,
                timeout=float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5")),
                generation=context.generation,
                token_used=token,
                invalidate_on_401=same_origin,
            ) as resp:
                raw = (_read_bounded(resp) or b"{}").decode("utf-8", "ignore")
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                continue
            out = _format_item_metadata_record(
                data, item_id_fallback=iid, base=base, token=token
            )
            _catalog_cache_set(
                cache_key, dict(out), epoch=epoch, ttl_sec=_catalog_ttl_sec("metadata")
            )
            _mark_catalog_ok()
            return _attach_thumb(out)
        except Exception as e:
            last_err = _format_http_error(e)
            _mark_catalog_error(last_err)
            continue
    if last_err:
        mark_error(last_err)
    return {}


_ORIG_GET_ITEM_METADATA = get_item_metadata


def get_items_metadata_batch(
    item_ids: list[str],
    *,
    token_override: str = "",
    server_url_override: str = "",
    user_id_override: str = "",
) -> dict[str, dict[str, object]]:
    """Fetch metadata for many items in one batched ``GET /Items?Ids=...`` request."""
    clean_ids: list[str] = []
    seen_ids: set[str] = set()
    for raw_id in item_ids or ():
        iid = str(raw_id or "").strip()
        if iid and iid not in seen_ids:
            seen_ids.add(iid)
            clean_ids.append(iid)
    epoch = catalog_epoch()
    context = _request_context()
    base = str(server_url_override or context.server_url or "").strip().rstrip("/")
    if not clean_ids or not base:
        return {}
    same_origin = not server_url_override or _same_server_origin(base, context.server_url)
    token = str(
        token_override or (context.catalog_token if same_origin else "") or ""
    ).strip()
    user_id = str(
        user_id_override or (context.catalog_user_id if same_origin else "") or ""
    ).strip()
    token_key = _catalog_token_key(token)

    results: dict[str, dict[str, object]] = {}
    uncached_ids: list[str] = []
    for iid in clean_ids:
        cache_key = f"meta:{base}:{user_id}:{iid}:{token_key}"
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            results[iid] = _attach_thumb(dict(cached))
        else:
            uncached_ids.append(iid)
    if not uncached_ids:
        _mark_catalog_ok()
        return results
    if get_item_metadata is not _ORIG_GET_ITEM_METADATA and _urlrequest.urlopen is _ORIG_URLOPEN:
        return results

    device_id = _catalog_device_id(context, token)
    headers = _emby_identity_headers(
        token=token,
        client_name=context.client_name,
        device_name=context.device_name,
        device_id=device_id,
        client_version=context.client_version,
    )
    timeout_sec = float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5"))
    fields = "MediaSources,Overview,PrimaryImageAspectRatio"

    for offset in range(0, len(uncached_ids), 100):
        chunk = uncached_ids[offset : offset + 100]
        query = _urlparse.urlencode({"Ids": ",".join(chunk), "Fields": fields})
        urls: list[str] = []
        if user_id:
            urls.append(f"{base}/Users/{_urlparse.quote(user_id)}/Items?{query}")
        urls.append(f"{base}/Items?{query}")
        for url in urls:
            req = _urlrequest.Request(url, method="GET")
            for k, v in headers.items():
                req.add_header(k, v)
            try:
                with _open_http(
                    req,
                    timeout=timeout_sec,
                    generation=context.generation,
                    token_used=token,
                    invalidate_on_401=same_origin,
                ) as resp:
                    raw = (_read_bounded(resp) or b"{}").decode("utf-8", "ignore")
                data = json.loads(raw) if raw.strip() else {}
                rows = _extract_items(data)
                for row in rows:
                    row_iid = str(row.get("Id") or row.get("id") or "").strip()
                    if not row_iid:
                        continue
                    out = _format_item_metadata_record(
                        row, item_id_fallback=row_iid, base=base, token=token
                    )
                    cache_key = f"meta:{base}:{user_id}:{row_iid}:{token_key}"
                    _catalog_cache_set(
                        cache_key, dict(out), epoch=epoch, ttl_sec=_catalog_ttl_sec("metadata")
                    )
                    results[row_iid] = _attach_thumb(out)
                _mark_catalog_ok()
                break
            except Exception as e:
                _mark_catalog_error(_format_http_error(e))
                continue
    return results


def _get_json(
    url: str, *, timeout: float = 5.0, token: str = "", generation: int | None = None
) -> object:
    # Pinned before the request leaves: a 401 that arrives after a configuration
    # change describes the old session and must not sign out the new one.
    if generation is None:
        generation = config_generation()
    req = _urlrequest.Request(url, method="GET")
    for k, v in _build_emby_headers(token=token).items():
        req.add_header(k, v)
    with _open_http(req, timeout=timeout, generation=generation, token_used=token) as resp:
        raw = (_read_bounded(resp) or b"{}").decode("utf-8", "ignore")
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def _ticks_to_seconds(value: object) -> float | None:
    try:
        if value is None:
            return None
        return float(value) / 10_000_000.0
    except Exception:
        return None


def _safe_int(value: object) -> int | None:
    try:
        if value is None:
            return None
        return int(value)
    except Exception:
        return None


def _stream_language(value: object) -> str:
    return str(value or "").strip().lower().replace("_", "-")


def _media_source_entry_id(entry: dict[str, object]) -> str:
    return str(
        entry.get("Id")
        or entry.get("id")
        or entry.get("MediaSourceId")
        or entry.get("mediaSourceId")
        or ""
    ).strip()


def _select_media_source_entry(
    data: dict[str, object], *, media_source_id: str = ""
) -> dict[str, object] | None:
    raw_sources = data.get("MediaSources")
    if not isinstance(raw_sources, list):
        return None
    sources = [ms for ms in raw_sources if isinstance(ms, dict)]
    if not sources:
        return None
    wanted = str(media_source_id or "").strip()
    if wanted:
        for ms in sources:
            if _media_source_entry_id(ms) == wanted:
                return ms
    return sources[0]


def _extract_video_stream_fields(streams: object) -> dict[str, object]:
    video_codec = ""
    video_profile = ""
    video_width: int | None = None
    video_height: int | None = None
    video_bit_depth: int | None = None
    video_fps: float | None = None
    video_bitrate: int | None = None
    video_range = ""
    video_range_type = ""
    dv_profile: int | None = None
    if isinstance(streams, list):
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            if str(stream.get("Type") or "").strip().lower() != "video":
                continue
            video_codec = str(stream.get("Codec") or "").strip().lower()
            video_profile = str(stream.get("Profile") or "").strip()
            video_width = _safe_int(stream.get("Width"))
            video_height = _safe_int(stream.get("Height"))
            video_bit_depth = _safe_int(stream.get("BitDepth"))
            for field in ("RealFrameRate", "AverageFrameRate"):
                try:
                    rate = float(stream.get(field) or 0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if rate > 0:
                    video_fps = rate
                    break
            video_bitrate = _safe_int(stream.get("BitRate"))
            video_range = str(stream.get("VideoRange") or "").strip()
            video_range_type = str(stream.get("VideoRangeType") or "").strip()
            dv_profile = _safe_int(stream.get("DvProfile"))
            break
    return {
        "video_codec": video_codec,
        "video_profile": video_profile,
        "video_width": video_width,
        "video_height": video_height,
        "video_bit_depth": video_bit_depth,
        "video_fps": video_fps,
        "video_bitrate": video_bitrate,
        "video_range": video_range,
        "video_range_type": video_range_type,
        "dv_profile": dv_profile,
    }


def _extract_stream_languages(
    data: dict[str, object],
    *,
    media_source_id: str = "",
) -> tuple[list[dict[str, object]], list[dict[str, object]], str, str]:
    selected_source = _select_media_source_entry(data, media_source_id=media_source_id)
    if isinstance(selected_source, dict) and isinstance(selected_source.get("MediaStreams"), list):
        streams = selected_source["MediaStreams"]
        default_audio_idx = _safe_int(selected_source.get("DefaultAudioStreamIndex"))
        if default_audio_idx is None:
            default_audio_idx = _safe_int(data.get("DefaultAudioStreamIndex"))
        default_sub_idx = _safe_int(selected_source.get("DefaultSubtitleStreamIndex"))
        if default_sub_idx is None:
            default_sub_idx = _safe_int(data.get("DefaultSubtitleStreamIndex"))
    else:
        raw = data.get("MediaStreams")
        streams = raw if isinstance(raw, list) else []
        default_audio_idx = _safe_int(data.get("DefaultAudioStreamIndex"))
        default_sub_idx = _safe_int(data.get("DefaultSubtitleStreamIndex"))

    audio_streams: list[dict[str, object]] = []
    subtitle_streams: list[dict[str, object]] = []
    for s in streams:
        if not isinstance(s, dict):
            continue
        idx = _safe_int(s.get("Index"))
        if idx is None:
            continue
        stype = str(s.get("Type") or "").strip().lower()
        if stype not in ("audio", "subtitle"):
            continue
        codec = str(s.get("Codec") or "").strip().lower()
        entry: dict[str, object] = {
            "index": idx,
            "language": _stream_language(s.get("Language")),
            "display": str(s.get("DisplayTitle") or s.get("Title") or "").strip(),
            "is_default": bool(s.get("IsDefault")),
        }
        if codec:
            entry["codec"] = codec
        if stype == "audio":
            if default_audio_idx is not None and idx == default_audio_idx:
                entry["is_default"] = True
            audio_streams.append(entry)
        else:
            if default_sub_idx is not None and idx == default_sub_idx:
                entry["is_default"] = True
            entry["is_forced"] = bool(s.get("IsForced"))
            entry["is_external"] = bool(s.get("IsExternal"))
            subtitle_streams.append(entry)

    def _selected_lang(rows: list[dict[str, object]]) -> str:
        for row in rows:
            if bool(row.get("is_default")) and str(row.get("language") or "").strip():
                return str(row.get("language") or "").strip()
        for row in rows:
            if str(row.get("language") or "").strip():
                return str(row.get("language") or "").strip()
        return ""

    return (
        audio_streams,
        subtitle_streams,
        _selected_lang(audio_streams),
        _selected_lang(subtitle_streams),
    )


def _item_year(data: dict[str, object]) -> str:
    year = ""
    try:
        py = data.get("ProductionYear")
        if py is not None:
            year = str(int(py))
    except Exception:
        year = ""
    if year:
        return year
    premiere = str(data.get("PremiereDate") or "").strip()
    if len(premiere) >= 4 and premiere[:4].isdigit():
        return premiere[:4]
    return ""


def _extract_media_source_id(data: dict[str, object]) -> str:
    direct = str(
        data.get("MediaSourceId")
        or data.get("mediaSourceId")
        or data.get("PrimaryMediaSourceId")
        or data.get("primaryMediaSourceId")
        or ""
    ).strip()
    if direct:
        return direct
    media_sources = data.get("MediaSources")
    if isinstance(media_sources, list):
        for ms in media_sources:
            if not isinstance(ms, dict):
                continue
            mid = str(
                ms.get("Id")
                or ms.get("id")
                or ms.get("MediaSourceId")
                or ms.get("mediaSourceId")
                or ""
            ).strip()
            if mid:
                return mid
    return ""


def _tmdb_provider_id(data: dict[str, object]) -> int | None:
    provider_ids = data.get("ProviderIds")
    if not isinstance(provider_ids, dict):
        return None
    raw = next(
        (value for key, value in provider_ids.items() if str(key or "").strip().lower() == "tmdb"),
        None,
    )
    try:
        value = int(str(raw or "").strip())
    except (TypeError, ValueError):
        return None
    return value if 0 < value <= 2_147_483_647 else None


def _library_label_from_path(path: object, *, title: str = "", series_name: str = "") -> str:
    """Best-effort library hint from an item's filesystem path.

    Jellyfin's item payloads carry no library name, so search results from two
    libraries with the same title and year are indistinguishable. The segment
    above the item's own folder is the library root on typical layouts; only
    that single label crosses into the UI, never the full path.
    """
    raw = str(path or "").replace("\\", "/")
    segs = [s for s in raw.split("/") if s]
    if len(segs) < 2:
        return ""
    for name in (series_name, title):
        n = str(name or "").strip().lower()
        if not n:
            continue
        for i, seg in enumerate(segs):
            cleaned = seg.strip().lower()
            if cleaned == n or cleaned.startswith(f"{n} (") or cleaned.startswith(f"{n}."):
                if i >= 1:
                    return segs[i - 1]
    # No segment matched the title, so the depth of the item under its library
    # is unknown. Guessing the parent directory names the item's own folder on
    # any nested layout, which reads as a library that does not exist. Say
    # nothing rather than label the item wrongly.
    return ""


def _normalize_catalog_item(data: dict[str, object], *, base: str, token: str) -> dict[str, object]:
    iid = str(data.get("Id") or "").strip()
    item_type = str(data.get("Type") or "").strip().lower()
    name = str(data.get("Name") or "").strip()
    series_name = str(data.get("SeriesName") or "").strip()
    try:
        season_num = (
            int(data.get("ParentIndexNumber"))
            if data.get("ParentIndexNumber") is not None
            else None
        )
    except Exception:
        season_num = None
    try:
        episode_num = int(data.get("IndexNumber")) if data.get("IndexNumber") is not None else None
    except Exception:
        episode_num = None

    title = name or "Item"
    subtitle = ""
    year = _item_year(data)
    if item_type == "episode":
        title = series_name or name or "Episode"
        parts: list[str] = []
        if season_num is not None and episode_num is not None:
            parts.append(f"S{season_num:02d}E{episode_num:02d}")
        elif episode_num is not None:
            parts.append(f"E{episode_num}")
        if name and name != title:
            parts.append(name)
        subtitle = " · ".join([p for p in parts if p])
    elif item_type == "movie":
        title = name or "Movie"
        subtitle = f"Movie · {year}" if year else "Movie"
    elif item_type == "series":
        title = name or "Series"
        subtitle = f"Series · {year}" if year else "Series"
    elif item_type:
        subtitle = item_type.title()

    tags = data.get("ImageTags") if isinstance(data.get("ImageTags"), dict) else {}
    primary_tag = str(tags.get("Primary") or data.get("PrimaryImageTag") or "").strip()
    backdrop_tags = (
        data.get("BackdropImageTags") if isinstance(data.get("BackdropImageTags"), list) else []
    )
    backdrop_tag = str(backdrop_tags[0] if backdrop_tags else "").strip()
    thumb = ""
    backdrop = ""
    if iid and base:
        thumb = f"{base}/Items/{_urlparse.quote(iid)}/Images/Primary"
        q: dict[str, str] = {}
        if primary_tag:
            q["tag"] = primary_tag
        if token:
            q["api_key"] = token
        if q:
            thumb = f"{thumb}?{_urlparse.urlencode(q)}"
        if backdrop_tag:
            backdrop = f"{base}/Items/{_urlparse.quote(iid)}/Images/Backdrop/0"
            backdrop_q: dict[str, str] = {"tag": backdrop_tag}
            if token:
                backdrop_q["api_key"] = token
            backdrop = f"{backdrop}?{_urlparse.urlencode(backdrop_q)}"

    user_data = data.get("UserData") if isinstance(data.get("UserData"), dict) else {}
    resume_pos = _ticks_to_seconds(user_data.get("PlaybackPositionTicks"))
    runtime_sec = _ticks_to_seconds(data.get("RunTimeTicks"))
    progress_percent = 0.0
    try:
        reported_progress = user_data.get("PlayedPercentage")
        if reported_progress is not None:
            progress_percent = max(0.0, min(100.0, float(reported_progress)))
        elif resume_pos is not None and runtime_sec is not None and runtime_sec > 0:
            progress_percent = max(0.0, min(100.0, (resume_pos / runtime_sec) * 100.0))
    except Exception:
        progress_percent = 0.0
    media_source_id = _extract_media_source_id(data)
    selected_source = _select_media_source_entry(data, media_source_id=media_source_id)
    audio_streams, subtitle_streams, audio_language, subtitle_language = _extract_stream_languages(
        data, media_source_id=media_source_id
    )
    # Some servers put video metadata only on the item. Keep that fallback
    # on the default version so projecting it later cannot erase known limits.
    # The selector falls back to the first source even for an unlisted ID.
    if media_source_id and _media_source_entry_id(selected_source or {}) != media_source_id:
        selected_source = None
    video_fields = _extract_video_stream_fields((selected_source or {}).get("MediaStreams"))
    if not any(video_fields.values()):
        video_fields = _extract_video_stream_fields(data.get("MediaStreams"))
    raw_media_sources = data.get("MediaSources")
    normalized_media_sources: list[dict[str, object]] = []
    if isinstance(raw_media_sources, list):
        valid_sources = [ms for ms in raw_media_sources if isinstance(ms, dict)]
        if len(valid_sources) > 1:
            for idx_ms, ms in enumerate(valid_sources):
                ms_id = _media_source_entry_id(ms) or f"source_{idx_ms}"
                ms_audio, ms_subs, ms_alang, ms_slang = _extract_stream_languages(
                    {"MediaSources": [ms], **{k: v for k, v in data.items() if k != "MediaSources"}},
                    media_source_id=ms_id,
                )
                ms_video = (
                    video_fields
                    if ms is selected_source
                    else _extract_video_stream_fields(ms.get("MediaStreams"))
                )
                normalized_media_sources.append(
                    {
                        "id": ms_id,
                        "media_source_id": ms_id,
                        "name": str(ms.get("Name") or f"Version {idx_ms + 1}").strip(),
                        "container": str(ms.get("Container") or "").strip(),
                        "audio_streams": ms_audio,
                        "subtitle_streams": ms_subs,
                        "audio_language": ms_alang,
                        "subtitle_language": ms_slang,
                        **ms_video,
                    }
                )

    out = {
        "item_id": iid,
        "title": title,
        "subtitle": subtitle,
        "type": item_type,
        "series_name": series_name,
        "series_id": str(data.get("SeriesId") or "").strip(),
        "thumbnail": thumb,
        "poster": thumb,
        "backdrop": backdrop,
        "year": year,
        "runtime_sec": runtime_sec,
        "resume_pos": resume_pos,
        "progress_percent": round(progress_percent, 2),
        "is_played": bool(user_data.get("Played")),
        "is_favorite": bool(user_data.get("IsFavorite")),
        "media_source_id": media_source_id,
        "overview": str(data.get("Overview") or "").strip(),
        "season_number": season_num,
        "episode_number": episode_num,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
        "audio_language": audio_language,
        "subtitle_language": subtitle_language,
        **video_fields,
        "tmdb_id": _tmdb_provider_id(data),
        "library_name": _library_label_from_path(
            data.get("Path"), title=title, series_name=series_name
        ),
    }
    if normalized_media_sources:
        out["media_sources"] = normalized_media_sources
    _attach_thumb(out)
    if out.get("thumbnail_local"):
        out["poster_local"] = out["thumbnail_local"]
    return out


def _extract_items(payload: object) -> list[dict[str, object]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        items = payload.get("Items")
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)]
    return []


def _extract_total_count(payload: object, default_count: int = 0) -> int:
    if isinstance(payload, dict):
        try:
            total = int(payload.get("TotalRecordCount"))
            if total >= 0:
                return total
        except Exception:
            pass
    return max(0, int(default_count))


def _catalog_request_inputs() -> tuple[str, str, str, int]:
    """Keep every fallback attempt tied to the same server configuration."""
    context = _request_context()
    return context.server_url, context.catalog_token, context.catalog_user_id, context.generation


def _project_item_media_source(
    item: dict[str, object], *, media_source_id: str = ""
) -> dict[str, object]:
    wanted = str(media_source_id or "").strip()
    if not wanted or not isinstance(item, dict):
        return item
    media_sources = item.get("media_sources")
    if not isinstance(media_sources, list):
        return item
    for ms in media_sources:
        if not isinstance(ms, dict):
            continue
        ms_id = str(ms.get("media_source_id") or ms.get("id") or "").strip()
        if ms_id == wanted:
            projected = dict(item)
            projected["media_source_id"] = ms_id
            for key in (
                "audio_streams",
                "subtitle_streams",
                "audio_language",
                "subtitle_language",
                "video_codec",
                "video_profile",
                "video_width",
                "video_height",
                "video_bit_depth",
                "video_fps",
                "video_range",
                "video_range_type",
                "dv_profile",
                "video_bitrate",
            ):
                if key in ms:
                    projected[key] = ms[key]
            return projected
    return item


def get_item_detail(
    item_id: str,
    *,
    refresh: bool = False,
    user_id_override: str = "",
    media_source_id: str = "",
) -> dict[str, object]:
    iid = str(item_id or "").strip()
    epoch = catalog_epoch()
    base, token, user_id, generation = _catalog_request_inputs()
    user_id = str(user_id_override or user_id or "").strip()
    if not iid or not base:
        return {}
    cache_key = f"detail:{base}:{user_id}:{iid}:{_catalog_token_key(token)}"
    if not refresh:
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            _mark_catalog_ok()
            return _attach_thumb(
                _project_item_media_source(dict(cached), media_source_id=media_source_id)
            )
    quoted = _urlparse.quote(iid)
    fields = (
        "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,RunTimeTicks,UserData,SeriesId,"
        "SeriesName,ParentIndexNumber,IndexNumber,MediaSources,MediaStreams,DefaultAudioStreamIndex,DefaultSubtitleStreamIndex,ProviderIds"
    )
    candidates: list[str] = []
    if user_id:
        candidates.append(f"{base}/Users/{_urlparse.quote(user_id)}/Items/{quoted}?Fields={fields}")
    # Some Jellyfin deployments require UserId context for /Items/{id};
    # include it explicitly to avoid server-side Guid-empty errors.
    if user_id:
        candidates.append(
            f"{base}/Items/{quoted}?UserId={_urlparse.quote(user_id)}&Fields={fields}"
        )
    else:
        candidates.append(f"{base}/Items/{quoted}?Fields={fields}")
    timeout = float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5"))
    for url in candidates:
        try:
            payload = _get_json(url, timeout=timeout, token=token, generation=generation)
            if isinstance(payload, dict) and payload:
                item = _normalize_catalog_item(payload, base=base, token=token)
                if str(item.get("item_id") or "").strip():
                    _catalog_cache_set(
                        cache_key, dict(item), epoch=epoch, ttl_sec=_catalog_ttl_sec("detail")
                    )
                    _mark_catalog_ok()
                    return _attach_thumb(
                        _project_item_media_source(dict(item), media_source_id=media_source_id)
                    )
        except Exception as e:
            _mark_catalog_error(str(e))
            continue
    return {}


def build_playback_device_profile(
    *,
    prefer_transcode: bool = False,
    max_streaming_bitrate: int | None = None,
) -> dict[str, object]:
    """Build a Jellyfin ``DeviceProfile`` so ``/PlaybackInfo`` emits HLS ``TranscodingUrl``.

    Jellyfin's ``StreamBuilder`` omits ``TranscodingUrl`` when ``DeviceProfile`` is
    absent because ``TranscodingProfiles`` is empty. Supplying an explicit HLS/TS
    ``h264`` transcode profile lets Jellyfin negotiate a server-validated
    ``TranscodingUrl`` carrying ``PlaySessionId``, ``DeviceId``, and ``ApiKey``.
    """
    bps = int(max_streaming_bitrate or 0)
    sub_text_method = "Encode" if prefer_transcode else "External"
    return {
        "MaxStreamingBitrate": bps if bps > 0 else 18_000_000,
        "DirectPlayProfiles": (
            []
            if prefer_transcode
            else [
                {"Type": "Video"},
                {"Type": "Audio"},
            ]
        ),
        "TranscodingProfiles": [
            {
                "Container": "ts",
                "Type": "Video",
                "VideoCodec": "h264",
                "AudioCodec": "aac,mp3,ac3,eac3,opus",
                "Protocol": "hls",
                "Context": "Streaming",
                "MaxAudioChannels": "6",
                "MinSegments": 1,
                "BreakOnNonKeyFrames": True,
            }
        ],
        "SubtitleProfiles": [
            {"Format": "srt", "Method": sub_text_method},
            {"Format": "subrip", "Method": sub_text_method},
            {"Format": "vtt", "Method": sub_text_method},
            {"Format": "ass", "Method": "Encode"},
            {"Format": "ssa", "Method": "Encode"},
            {"Format": "pgssub", "Method": "Encode"},
            {"Format": "dvdsub", "Method": "Encode"},
            {"Format": "dvbsub", "Method": "Encode"},
            {"Format": "xsub", "Method": "Encode"},
        ],
    }


def resolve_playback_url(
    item_id: str,
    *,
    prefer_transcode: bool = False,
    media_source_id: str = "",
    audio_stream_index: str = "",
    subtitle_stream_index: str = "",
    max_height: int | None = None,
    max_framerate: int | None = None,
    max_streaming_bitrate: int | None = None,
    user_id_override: str = "",
) -> dict[str, object]:
    """
    Ask Jellyfin for a playable URL for an item, preferring transcode when requested.
    Returns: {"url": str, "method": str, "media_source_id": str}
    """
    iid = str(item_id or "").strip()
    epoch = catalog_epoch()
    base, token, user_id, generation = _catalog_request_inputs()
    user_id = str(user_id_override or user_id or "").strip()
    if not iid or not base:
        return {"url": "", "method": "none", "media_source_id": ""}
    mid = str(media_source_id or "").strip()
    aidx = str(audio_stream_index or "").strip()
    sidx = str(subtitle_stream_index or "").strip()
    h = int(max_height or 0) if max_height else 0
    bps = int(max_streaming_bitrate or 0)
    cache_key = f"playback:{base}:{user_id}:{iid}:{int(bool(prefer_transcode))}:{mid}:{aidx}:{sidx}:{h}:{bps}"
    if not prefer_transcode:
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            out = dict(cached)
            if isinstance(out.get("url"), str) and out.get("url"):
                return out

    path = f"/Items/{_urlparse.quote(iid)}/PlaybackInfo"
    endpoint = f"{base}{path}"
    timeout = float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5"))

    payload: dict[str, object] = {
        "UserId": user_id or None,
        "EnableDirectPlay": not bool(prefer_transcode),
        "EnableDirectStream": not bool(prefer_transcode),
        "EnableTranscoding": True,
        "DeviceProfile": build_playback_device_profile(
            prefer_transcode=bool(prefer_transcode),
            max_streaming_bitrate=bps,
        ),
    }
    if mid:
        payload["MediaSourceId"] = mid
    if aidx != "":
        try:
            payload["AudioStreamIndex"] = int(aidx)
        except Exception:
            pass
    if sidx != "":
        try:
            payload["SubtitleStreamIndex"] = int(sidx)
        except Exception:
            pass
    if h > 0:
        payload["MaxHeight"] = h
    if prefer_transcode and max_framerate:
        payload["MaxFramerate"] = max_framerate
        payload["EnableVideoStreamCopy"] = False
    if bps > 0:
        payload["MaxStreamingBitrate"] = bps

    def _request(method: str) -> object:
        req_url = endpoint
        if user_id:
            sep = "&" if "?" in req_url else "?"
            req_url = f"{req_url}{sep}UserId={_urlparse.quote(user_id)}"
        if method == "POST":
            req = _urlrequest.Request(
                req_url, data=json.dumps(payload).encode("utf-8"), method="POST"
            )
            req.add_header("Content-Type", "application/json")
        else:
            req = _urlrequest.Request(req_url, method="GET")
        for k, v in _build_emby_headers(token=token).items():
            req.add_header(k, v)
        with _open_http(
            req, timeout=timeout, generation=generation, token_used=token
        ) as resp:
            raw = (_read_bounded(resp) or b"{}").decode("utf-8", "ignore")
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except Exception:
            return {}

    data: dict[str, object] = {}
    last_err = ""
    for method in ("POST", "GET"):
        try:
            raw = _request(method)
            if isinstance(raw, dict):
                data = raw
                if data:
                    break
        except Exception as e:
            last_err = _format_http_error(e)
            _mark_catalog_error(last_err)
            continue

    media_sources = (
        data.get("MediaSources")
        if isinstance(data, dict) and isinstance(data.get("MediaSources"), list)
        else []
    )
    dict_sources = [s for s in media_sources if isinstance(s, dict)]
    matched_mid = next(
        (
            source
            for source in dict_sources
            if mid
            and (
                str(source.get("Id") or "").strip() == mid
                or str(source.get("MediaSourceId") or "").strip() == mid
            )
        ),
        None,
    )
    selected: dict[str, object] = (
        matched_mid if matched_mid is not None else (dict_sources[0] if dict_sources else {})
    )

    if prefer_transcode and not selected.get("TranscodingUrl"):
        for source in dict_sources:
            if source.get("TranscodingUrl"):
                selected = source
                break

    rel_url = ""
    method = "none"
    if isinstance(selected, dict):
        if prefer_transcode:
            rel_url = str(selected.get("TranscodingUrl") or "").strip()
            if rel_url:
                method = "transcode"
        elif not rel_url:
            rel_url = str(selected.get("DirectStreamUrl") or "").strip()
            if rel_url:
                method = "direct"

    if rel_url and rel_url.startswith("/"):
        rel_url = f"{base}{rel_url}"
        if token:
            try:
                parts = _urlparse.urlsplit(rel_url)
                q = dict(_urlparse.parse_qsl(parts.query, keep_blank_values=True))
                if "ApiKey" not in q and "api_key" not in q:
                    key_name = "ApiKey" if parts.path.lower().endswith(".m3u8") else "api_key"
                    q[key_name] = token
                    rel_url = _urlparse.urlunsplit(
                        (
                            parts.scheme,
                            parts.netloc,
                            parts.path,
                            _urlparse.urlencode(q),
                            parts.fragment,
                        )
                    )
            except Exception as exc:
                logger.debug("jellyfin_token_injection_skipped error=%s", type(exc).__name__)

    play_session_id = str((data.get("PlaySessionId") if isinstance(data, dict) else "") or "").strip()
    if not play_session_id and rel_url:
        try:
            q = dict(_urlparse.parse_qsl(_urlparse.urlsplit(rel_url).query, keep_blank_values=True))
            play_session_id = str(
                q.get("PlaySessionId") or q.get("playSessionId") or q.get("play_session_id") or ""
            ).strip()
        except Exception:
            play_session_id = ""
    if prefer_transcode and rel_url and play_session_id and "playsessionid=" not in rel_url.lower():
        sep = "&" if "?" in rel_url else "?"
        rel_url = f"{rel_url}{sep}PlaySessionId={_urlparse.quote(play_session_id, safe='')}"

    out_mid = str(
        (selected.get("Id") if isinstance(selected, dict) else "")
        or (selected.get("MediaSourceId") if isinstance(selected, dict) else "")
        or mid
        or ""
    ).strip()
    out: dict[str, object] = {"url": rel_url, "method": method, "media_source_id": out_mid}
    if play_session_id:
        out["play_session_id"] = play_session_id
    if rel_url:
        # Transcode URLs embed a single-use PlaySessionId invalidated on stop;
        # caching them causes subsequent replays to hit a dead transcode session.
        if method != "transcode":
            _catalog_cache_set(cache_key, dict(out), epoch=epoch, ttl_sec=_catalog_ttl_sec("detail"))
        _mark_catalog_ok()
    elif last_err:
        mark_error(last_err)
    return out


def _episode_rank(season_num: int | None, episode_num: int | None) -> int:
    if season_num is None or episode_num is None:
        return -1
    return (int(season_num) * 100000) + int(episode_num)


def _adjacent_from_episodes(
    episodes: list[dict[str, object]],
    *,
    cur_id: str,
    cur_season: int,
    cur_episode: int,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    cur_rank = _episode_rank(cur_season, cur_episode)
    cur_idx = -1
    if cur_id:
        for idx, ep in enumerate(episodes):
            if str(ep.get("item_id") or "").strip() == cur_id:
                cur_idx = idx
                break

    prev: dict[str, object] | None = None
    nxt: dict[str, object] | None = None
    if cur_idx >= 0:
        if cur_idx > 0:
            prev = episodes[cur_idx - 1]
        if cur_idx + 1 < len(episodes):
            nxt = episodes[cur_idx + 1]
        return prev, nxt

    for ep in episodes:
        rank = _episode_rank(
            _safe_int(ep.get("season_number")), _safe_int(ep.get("episode_number"))
        )
        if rank < 0:
            continue
        if rank < cur_rank:
            prev = ep
        elif nxt is None and rank > cur_rank:
            nxt = ep
    return prev, nxt


def _season_number_from_row(row: dict[str, object]) -> int | None:
    for key in ("IndexNumber", "ParentIndexNumber", "SeasonNumber"):
        n = _safe_int(row.get(key))
        if n is not None:
            return int(n)
    name = str(row.get("Name") or "").strip()
    if not name:
        return None
    m = re.search(r"(?:season|s)\s*([0-9]{1,4})", name, re.IGNORECASE)
    if m:
        return _safe_int(m.group(1))
    m = re.search(r"\b([0-9]{1,4})\b", name)
    if m:
        return _safe_int(m.group(1))
    return None


def _fetch_series_seasons(
    *,
    base: str,
    series_id: str,
    user_id: str,
    timeout: float,
    token: str,
    generation: int,
) -> list[dict[str, object]]:
    sid = _urlparse.quote(series_id)
    uid = _urlparse.quote(user_id) if user_id else ""
    candidates: list[str] = []
    if uid:
        candidates.append(f"{base}/Shows/{sid}/Seasons?UserId={uid}")
    candidates.append(f"{base}/Shows/{sid}/Seasons")
    q = _urlparse.urlencode(
        {
            "ParentId": series_id,
            "IncludeItemTypes": "Season",
            "Recursive": "true",
            "Limit": "300",
            "SortBy": "SortName",
            "SortOrder": "Ascending",
            "Fields": "IndexNumber,ParentIndexNumber",
        }
    )
    if uid:
        candidates.append(f"{base}/Users/{uid}/Items?{q}")
    candidates.append(f"{base}/Items?{q}")

    by_num: dict[int, dict[str, object]] = {}
    for url in candidates:
        try:
            rows = _extract_items(_get_json(url, timeout=timeout, token=token, generation=generation))
        except Exception as e:
            _mark_catalog_error(str(e))
            continue
        for row in rows:
            season_num = _season_number_from_row(row)
            if season_num is None:
                continue
            season_id = str(row.get("Id") or row.get("id") or "").strip()
            cur = by_num.get(season_num)
            if not isinstance(cur, dict):
                by_num[season_num] = {"season_number": season_num, "season_id": season_id}
            elif not str(cur.get("season_id") or "").strip() and season_id:
                cur["season_id"] = season_id
    return [by_num[k] for k in sorted(by_num.keys())]


def _fetch_series_episodes_for_season(
    *,
    base: str,
    series_id: str,
    season_id: str,
    user_id: str,
    fields: str,
    timeout: float,
    token: str,
    generation: int,
) -> list[dict[str, object]]:
    sid = _urlparse.quote(series_id)
    seas = _urlparse.quote(season_id)
    uid = _urlparse.quote(user_id) if user_id else ""
    fields_q = _urlparse.quote(fields)
    candidates: list[str] = []
    if uid:
        candidates.append(
            f"{base}/Shows/{sid}/Episodes?SeasonId={seas}&UserId={uid}&Limit=5000&Fields={fields_q}"
        )
    candidates.append(f"{base}/Shows/{sid}/Episodes?SeasonId={seas}&Limit=5000&Fields={fields_q}")
    q = _urlparse.urlencode(
        {
            "ParentId": season_id,
            "IncludeItemTypes": "Episode",
            "Recursive": "true",
            "SortBy": "ParentIndexNumber,IndexNumber",
            "SortOrder": "Ascending",
            "Limit": "5000",
            "Fields": fields,
        }
    )
    if uid:
        candidates.append(f"{base}/Users/{uid}/Items?{q}")
    candidates.append(f"{base}/Items?{q}")

    rows_by_id: dict[str, dict[str, object]] = {}
    for url in candidates:
        try:
            rows = _extract_items(_get_json(url, timeout=timeout, token=token, generation=generation))
        except Exception as e:
            _mark_catalog_error(str(e))
            continue
        for row in rows:
            rid = str(row.get("Id") or row.get("id") or "").strip()
            if rid and rid not in rows_by_id:
                rows_by_id[rid] = row
        if rows_by_id:
            break
    return list(rows_by_id.values())


def _fetch_series_episodes_for_season_number(
    *,
    base: str,
    series_id: str,
    season_number: int,
    user_id: str,
    fields: str,
    timeout: float,
    token: str,
    generation: int,
) -> list[dict[str, object]]:
    uid = _urlparse.quote(user_id) if user_id else ""
    q = _urlparse.urlencode(
        {
            "IncludeItemTypes": "Episode",
            "Recursive": "true",
            "SeriesId": series_id,
            "ParentIndexNumber": str(int(season_number)),
            "SortBy": "ParentIndexNumber,IndexNumber",
            "SortOrder": "Ascending",
            "Limit": "5000",
            "Fields": fields,
        }
    )
    candidates: list[str] = []
    if uid:
        candidates.append(f"{base}/Users/{uid}/Items?{q}")
    candidates.append(f"{base}/Items?{q}")

    rows_by_id: dict[str, dict[str, object]] = {}
    for url in candidates:
        try:
            rows = _extract_items(_get_json(url, timeout=timeout, token=token, generation=generation))
        except Exception as e:
            _mark_catalog_error(str(e))
            continue
        for row in rows:
            rid = str(row.get("Id") or row.get("id") or "").strip()
            if rid and rid not in rows_by_id:
                rows_by_id[rid] = row
        if rows_by_id:
            break
    return list(rows_by_id.values())


def get_adjacent_episodes(item_id: str, *, refresh: bool = False) -> dict[str, object]:
    iid = str(item_id or "").strip()
    epoch = catalog_epoch()
    base, token, user_id, generation = _catalog_request_inputs()
    if not iid or not base:
        return {"prev": None, "next": None}
    cache_key = f"adjacent:{base}:{user_id}:{iid}"
    if not refresh:
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            prev = cached.get("prev") if isinstance(cached.get("prev"), dict) else None
            nxt = cached.get("next") if isinstance(cached.get("next"), dict) else None
            _mark_catalog_ok()
            return {
                "prev": _attach_thumb(dict(prev)) if isinstance(prev, dict) else None,
                "next": _attach_thumb(dict(nxt)) if isinstance(nxt, dict) else None,
            }

    detail = get_item_detail(iid, refresh=refresh)
    if not isinstance(detail, dict):
        return {"prev": None, "next": None}
    if str(detail.get("type") or "").strip().lower() != "episode":
        payload = {"prev": None, "next": None}
        _catalog_cache_set(cache_key, payload, epoch=epoch, ttl_sec=_catalog_ttl_sec("detail"))
        return payload

    series_id = str(detail.get("series_id") or "").strip()
    series_name = str(detail.get("series_name") or detail.get("title") or "").strip()
    cur_season = _safe_int(detail.get("season_number"))
    cur_episode = _safe_int(detail.get("episode_number"))
    if cur_season is None or cur_episode is None:
        payload = {"prev": None, "next": None}
        _catalog_cache_set(cache_key, payload, epoch=epoch, ttl_sec=_catalog_ttl_sec("detail"))
        return payload

    fields = (
        "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,RunTimeTicks,UserData,SeriesId,"
        "SeriesName,ParentIndexNumber,IndexNumber"
    )
    candidates: list[str] = []
    # Primary fetch path: series-scoped episode listing.
    if series_id:
        if user_id:
            candidates.append(
                f"{base}/Shows/{_urlparse.quote(series_id)}/Episodes?"
                f"UserId={_urlparse.quote(user_id)}&Limit=5000&Fields={_urlparse.quote(fields)}"
            )
        candidates.append(
            f"{base}/Shows/{_urlparse.quote(series_id)}/Episodes?"
            f"Limit=5000&Fields={_urlparse.quote(fields)}"
        )
        # Fallback fetch path: items query with explicit SeriesId.
        q_series = _urlparse.urlencode(
            {
                "IncludeItemTypes": "Episode",
                "Recursive": "true",
                "SeriesId": series_id,
                "SortBy": "ParentIndexNumber,IndexNumber",
                "SortOrder": "Ascending",
                "Limit": "5000",
                "Fields": fields,
            }
        )
        if user_id:
            candidates.append(f"{base}/Users/{_urlparse.quote(user_id)}/Items?{q_series}")
        candidates.append(f"{base}/Items?{q_series}")

    # Last-resort fallback when SeriesId is missing/unstable on some libraries:
    # search episode items by series name and filter to exact series match later.
    if series_name:
        q_name = _urlparse.urlencode(
            {
                "IncludeItemTypes": "Episode",
                "Recursive": "true",
                "SearchTerm": series_name,
                "SortBy": "ParentIndexNumber,IndexNumber",
                "SortOrder": "Ascending",
                "Limit": "5000",
                "Fields": fields,
            }
        )
        if user_id:
            candidates.append(f"{base}/Users/{_urlparse.quote(user_id)}/Items?{q_name}")
        candidates.append(f"{base}/Items?{q_name}")

    timeout = float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5"))
    cur_id = str(detail.get("item_id") or iid).strip()
    episodes: dict[str, dict[str, object]] = {}
    wanted_name = series_name.lower()

    def add_rows(rows: list[dict[str, object]]) -> set[str]:
        # Keep only ordering keys and the original record. Building a catalog
        # item also schedules thumbnail work and extracts all stream metadata.
        matched = set()
        for row in rows:
            rid = str(row.get("Id") or "").strip()
            if not rid or str(row.get("Type") or "").strip().lower() != "episode":
                continue
            row_series = str(row.get("SeriesId") or "").strip()
            if series_id and row_series:
                if row_series != series_id:
                    continue
            elif not wanted_name or str(row.get("SeriesName") or "").strip().lower() != wanted_name:
                continue
            season = _safe_int(row.get("ParentIndexNumber"))
            number = _safe_int(row.get("IndexNumber"))
            if season is None or number is None:
                continue
            matched.add(rid)
            if rid not in episodes:
                episodes[rid] = {
                    "item_id": rid, "season_number": season, "episode_number": number, "row": row,
                }

        return matched

    def neighbors():
        ordered = sorted(
            episodes.values(),
            key=lambda ep: (ep["season_number"], ep["episode_number"], ep["item_id"]),
        )
        return _adjacent_from_episodes(
            ordered, cur_id=cur_id, cur_season=cur_season, cur_episode=cur_episode
        )

    for url in candidates:
        try:
            payload = _get_json(url, timeout=timeout, token=token, generation=generation)
            rows = _extract_items(payload)
            matched = add_rows(rows)
            # Empty, unrelated, truncated or current-only responses may need
            # the unscoped or Items fallback. Keep partial rows for rank lookup.
            if (
                cur_id in matched and len(matched) > 1
                and len(matched) == len(rows) == _extract_total_count(payload)
            ):
                break
        except Exception as e:
            _mark_catalog_error(str(e))
            continue

    if not episodes:
        payload = {"prev": None, "next": None}
        _catalog_cache_set(cache_key, payload, epoch=epoch, ttl_sec=_catalog_ttl_sec("detail"))
        return payload

    prev, nxt = neighbors()

    # Some Jellyfin libraries return only the current season on generic episode listings.
    # If we're at a season boundary and a side is missing, probe adjacent seasons explicitly.
    if series_id and (prev is None or nxt is None):
        seasons = _fetch_series_seasons(
            base=base,
            series_id=series_id,
            user_id=user_id,
            timeout=timeout,
            token=token,
            generation=generation,
        )
        if not seasons:
            probe = max(
                2,
                min(
                    24,
                    int(float(os.getenv("RELAYTV_JELLYFIN_ADJACENT_SEASON_PROBE_MAX", "8") or "8")),
                ),
            )
            lo = max(1, int(cur_season) - probe)
            hi = int(cur_season) + probe
            seasons = [
                {"season_number": sn, "season_id": ""}
                for sn in range(lo, hi + 1)
                if sn != int(cur_season)
            ]

        fetched_seasons: set[str] = set()
        for need_prev in (True, False):
            if need_prev and prev is not None:
                continue
            if (not need_prev) and nxt is not None:
                continue
            season_iter = reversed(seasons) if need_prev else seasons
            for season in season_iter:
                season_num = _safe_int(season.get("season_number"))
                season_id = str(season.get("season_id") or "").strip()
                if season_num is None:
                    continue
                if need_prev and season_num >= int(cur_season):
                    continue
                if (not need_prev) and season_num <= int(cur_season):
                    continue
                cache_key_season = f"{season_num}:{season_id or '#'}"
                if cache_key_season in fetched_seasons:
                    continue
                fetched_seasons.add(cache_key_season)
                if season_id:
                    extra_rows = _fetch_series_episodes_for_season(
                        base=base,
                        series_id=series_id,
                        season_id=season_id,
                        user_id=user_id,
                        fields=fields,
                        timeout=timeout,
                        token=token,
                        generation=generation,
                    )
                else:
                    extra_rows = _fetch_series_episodes_for_season_number(
                        base=base,
                        series_id=series_id,
                        season_number=int(season_num),
                        user_id=user_id,
                        fields=fields,
                        timeout=timeout,
                        token=token,
                        generation=generation,
                    )
                before = len(episodes)
                add_rows(extra_rows)
                if len(episodes) != before:
                    prev, nxt = neighbors()
                if need_prev and prev is not None:
                    break
                if (not need_prev) and nxt is not None:
                    break

    payload = {
        key: _normalize_catalog_item(ep["row"], base=base, token=token) if ep else None
        for key, ep in (("prev", prev), ("next", nxt))
    }
    _catalog_cache_set(cache_key, payload, epoch=epoch, ttl_sec=_catalog_ttl_sec("detail"))
    _mark_catalog_ok()
    return {key: dict(ep) if ep else None for key, ep in payload.items()}


def search_catalog(query: str, *, limit: int = 30, refresh: bool = False) -> dict[str, object]:
    q = str(query or "").strip()
    if not q:
        return {"query": "", "items": [], "count": 0}
    lim = max(1, min(100, int(limit)))
    epoch = catalog_epoch()
    base, token, user_id, generation = _catalog_request_inputs()
    if not base:
        return {"query": q, "items": [], "count": 0}
    cache_key = f"search:{base}:{user_id}:{lim}:{q.lower()}"
    if not refresh:
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            _mark_catalog_ok()
            items = cached.get("items") if isinstance(cached.get("items"), list) else []
            norm_items = [_attach_thumb(dict(it)) for it in items if isinstance(it, dict)]
            return {
                "query": str(cached.get("query") or q),
                "items": norm_items,
                "count": int(cached.get("count") or len(norm_items)),
            }
    params = _urlparse.urlencode(
        {
            "SearchTerm": q,
            "Recursive": "true",
            "Limit": str(lim),
            "IncludeItemTypes": "Movie,Episode,Series",
            "Fields": "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,RunTimeTicks,UserData,SeriesName,ParentIndexNumber,IndexNumber,Path",
        }
    )
    candidates: list[str] = []
    if user_id:
        candidates.append(f"{base}/Users/{_urlparse.quote(user_id)}/Items?{params}")
    candidates.append(f"{base}/Items?{params}")
    timeout = float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5"))
    items: list[dict[str, object]] = []
    for url in candidates:
        try:
            payload = _get_json(url, timeout=timeout, token=token, generation=generation)
            items = _extract_items(payload)
            if items:
                break
        except Exception as e:
            _mark_catalog_error(str(e))
            continue
    out = [_normalize_catalog_item(it, base=base, token=token) for it in items]
    out = [x for x in out if str(x.get("item_id") or "").strip()]
    payload = {"query": q, "items": out, "count": len(out)}
    _catalog_cache_set(cache_key, payload, epoch=epoch, ttl_sec=_catalog_ttl_sec("search"))
    _mark_catalog_ok()
    return payload


def get_home_rows(*, limit: int = 24, refresh: bool = False) -> dict[str, object]:
    lim = max(1, min(60, int(limit)))
    epoch = catalog_epoch()
    base, token, user_id, generation = _catalog_request_inputs()
    if not base:
        return {"rows": [], "generated_ts": int(time.time())}
    with _LOCK:
        server_type = str(_STATUS.get("server_type") or "jellyfin").strip().lower()
    cache_key = f"home:{server_type}:{base}:{user_id}:{lim}"
    if not refresh:
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            _mark_catalog_ok()
            rows = list(cached.get("rows") or [])
            norm_rows: list[dict[str, object]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                items = row.get("items") if isinstance(row.get("items"), list) else []
                norm_items = [_attach_thumb(dict(it)) for it in items if isinstance(it, dict)]
                nr = dict(row)
                nr["items"] = norm_items
                norm_rows.append(nr)
            return {
                "rows": norm_rows,
                "generated_ts": int(cached.get("generated_ts") or int(time.time())),
            }
    fields = "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,RunTimeTicks,UserData,SeriesName,ParentIndexNumber,IndexNumber"

    def _first_items(urls: list[str]) -> list[dict[str, object]]:
        timeout = float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5"))
        for u in urls:
            try:
                payload = _get_json(u, timeout=timeout, token=token, generation=generation)
                items = _extract_items(payload)
                if items:
                    return items
            except Exception as e:
                _mark_catalog_error(str(e))
                continue
        return []

    rows: list[dict[str, object]] = []

    continue_urls: list[str] = []
    if user_id:
        continue_urls.append(
            f"{base}/Users/{_urlparse.quote(user_id)}/Items/Resume?Limit={lim}&Fields={_urlparse.quote(fields)}"
        )
    next_up_urls: list[str] = []
    if user_id:
        next_up_urls.append(
            f"{base}/Shows/NextUp?UserId={_urlparse.quote(user_id)}&Limit={lim}&Fields={_urlparse.quote(fields)}"
        )
    movies_urls: list[str] = []
    if user_id:
        movies_urls.append(
            f"{base}/Users/{_urlparse.quote(user_id)}/Items?"
            f"IncludeItemTypes=Movie&Recursive=true&SortBy=DateCreated&SortOrder=Descending&Limit={lim}&Fields={_urlparse.quote(fields)}"
        )
    movies_urls.append(
        f"{base}/Items?"
        f"IncludeItemTypes=Movie&Recursive=true&SortBy=DateCreated&SortOrder=Descending&Limit={lim}&Fields={_urlparse.quote(fields)}"
    )
    shows_urls: list[str] = []
    if user_id:
        shows_urls.append(
            f"{base}/Users/{_urlparse.quote(user_id)}/Items?"
            f"IncludeItemTypes=Episode&Recursive=true&SortBy=DateCreated&SortOrder=Descending&Limit={lim}&Fields={_urlparse.quote(fields)}"
        )
    shows_urls.append(
        f"{base}/Items?"
        f"IncludeItemTypes=Episode&Recursive=true&SortBy=DateCreated&SortOrder=Descending&Limit={lim}&Fields={_urlparse.quote(fields)}"
    )
    latest_urls: list[str] = []
    if user_id:
        latest_urls.append(f"{base}/Users/{_urlparse.quote(user_id)}/Items/Latest?Limit={lim}")
    latest_urls.append(f"{base}/Items/Latest?Limit={lim}")

    specs = []
    if server_type != "emby":
        specs.extend(
            [
                ("continue_watching", "Continue Watching", continue_urls),
                ("next_up", "Next Up", next_up_urls),
            ]
        )
    specs.extend(
        [
            ("movies", "Movies", movies_urls),
            ("shows", "Shows", shows_urls),
            ("recently_added", "Recently Added", latest_urls),
        ]
    )
    for row_id, title, urls in specs:
        items = _first_items(urls)
        norm = [_normalize_catalog_item(it, base=base, token=token) for it in items]
        norm = [x for x in norm if str(x.get("item_id") or "").strip()]
        rows.append({"id": row_id, "title": title, "items": norm})
    payload = {"rows": rows, "generated_ts": int(time.time())}
    _catalog_cache_set(cache_key, payload, epoch=epoch, ttl_sec=_catalog_ttl_sec("home"))
    _mark_catalog_ok()
    return payload


def _catalog_page(
    candidates: list[str], *, token: str, generation: int,
) -> tuple[list[dict[str, object]], int]:
    """Only a successful empty listing can end a paginated catalog."""
    timeout = float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5"))
    received_page = False
    for url in candidates:
        try:
            payload = _get_json(url, timeout=timeout, token=token, generation=generation)
            records = payload.get("Items") if isinstance(payload, dict) else payload
            if not isinstance(records, list):
                raise ValueError("Missing Jellyfin catalog items")
            rows = _extract_items(payload)
            total = _extract_total_count(payload, len(rows))
            if rows or total:
                return rows, total
            received_page = True
        except Exception as exc:
            _mark_catalog_error(str(exc))
            if isinstance(exc, _urlerror.HTTPError) and exc.code == 403:
                # Do not retry a denied user listing via the unscoped endpoint.
                # Retire cached pages too, or they can repopulate the evicted prefix.
                if generation == config_generation():
                    _catalog_cache_clear()
                raise
    if not received_page:
        raise RuntimeError("Jellyfin catalog page unavailable")
    return [], 0


def list_movies(
    *,
    sort: str = "added",
    limit: int = 60,
    start_index: int = 0,
    starts_with: str = "",
    refresh: bool = False,
) -> dict[str, object]:
    lim = max(1, min(5000, int(limit)))
    start = max(0, int(start_index))
    epoch = catalog_epoch()
    base, token, user_id, generation = _catalog_request_inputs()
    if not base:
        return {
            "items": [],
            "count": 0,
            "sort": str(sort or "added"),
            "start_index": start,
            "limit": lim,
            "next_start_index": None,
            "starts_with": str(starts_with or "").strip().upper(),
        }

    sort_key = str(sort or "added").strip().lower()
    sort_map: dict[str, tuple[str, str]] = {
        "added": ("DateCreated", "Descending"),
        "title_asc": ("SortName", "Ascending"),
        "title_desc": ("SortName", "Descending"),
        "year_desc": ("ProductionYear,SortName", "Descending"),
        "year_asc": ("ProductionYear,SortName", "Ascending"),
    }
    sort_by, sort_order = sort_map.get(sort_key, sort_map["added"])
    letter = str(starts_with or "").strip()
    if letter:
        letter = letter[0].upper()

    cache_key = f"movies:{base}:{user_id}:{sort_key}:{lim}:{start}:{letter}"
    if not refresh:
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            _mark_catalog_ok()
            items = cached.get("items") if isinstance(cached.get("items"), list) else []
            out_items = [_attach_thumb(dict(it)) for it in items if isinstance(it, dict)]
            return {
                "items": out_items,
                "count": int(cached.get("count") or len(out_items)),
                "sort": str(cached.get("sort") or sort_key),
                "start_index": int(cached.get("start_index") or start),
                "limit": int(cached.get("limit") or lim),
                "next_start_index": cached.get("next_start_index"),
                "starts_with": str(cached.get("starts_with") or letter),
            }

    fields = "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,RunTimeTicks,UserData,SeriesName,ParentIndexNumber,IndexNumber"
    params: dict[str, str] = {
        "IncludeItemTypes": "Movie",
        "Recursive": "true",
        "SortBy": sort_by,
        "SortOrder": sort_order,
        "StartIndex": str(start),
        "Limit": str(lim),
        "Fields": fields,
    }
    if letter:
        params["NameStartsWithOrGreater"] = letter
    q = _urlparse.urlencode(params)

    candidates: list[str] = []
    if user_id:
        candidates.append(f"{base}/Users/{_urlparse.quote(user_id)}/Items?{q}")
    candidates.append(f"{base}/Items?{q}")

    rows, total = _catalog_page(candidates, token=token, generation=generation)

    items = [_normalize_catalog_item(it, base=base, token=token) for it in rows]
    items = [x for x in items if str(x.get("item_id") or "").strip()]
    next_start: int | None = None
    if start + len(items) < total:
        next_start = start + len(items)

    out = {
        "items": items,
        "count": total if total > 0 else len(items),
        "sort": sort_key,
        "start_index": start,
        "limit": lim,
        "next_start_index": next_start,
        "starts_with": letter,
    }
    _catalog_cache_set(cache_key, out, epoch=epoch, ttl_sec=_catalog_ttl_sec("search"))
    _mark_catalog_ok()
    return out


def list_series(
    *,
    sort: str = "title_asc",
    limit: int = 60,
    start_index: int = 0,
    starts_with: str = "",
    refresh: bool = False,
) -> dict[str, object]:
    lim = max(1, min(5000, int(limit)))
    start = max(0, int(start_index))
    epoch = catalog_epoch()
    base, token, user_id, generation = _catalog_request_inputs()
    if not base:
        return {
            "items": [],
            "count": 0,
            "sort": str(sort or "title_asc"),
            "start_index": start,
            "limit": lim,
            "next_start_index": None,
            "starts_with": str(starts_with or "").strip().upper(),
        }

    sort_key = str(sort or "title_asc").strip().lower()
    sort_map: dict[str, tuple[str, str]] = {
        "title_asc": ("SortName", "Ascending"),
        "title_desc": ("SortName", "Descending"),
        "added": ("DateCreated", "Descending"),
        "year_desc": ("ProductionYear,SortName", "Descending"),
        "year_asc": ("ProductionYear,SortName", "Ascending"),
    }
    sort_by, sort_order = sort_map.get(sort_key, sort_map["title_asc"])
    letter = str(starts_with or "").strip()
    if letter:
        letter = letter[0].upper()

    cache_key = f"series:{base}:{user_id}:{sort_key}:{lim}:{start}:{letter}"
    if not refresh:
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            _mark_catalog_ok()
            items = cached.get("items") if isinstance(cached.get("items"), list) else []
            out_items = [_attach_thumb(dict(it)) for it in items if isinstance(it, dict)]
            return {
                "items": out_items,
                "count": int(cached.get("count") or len(out_items)),
                "sort": str(cached.get("sort") or sort_key),
                "start_index": int(cached.get("start_index") or start),
                "limit": int(cached.get("limit") or lim),
                "next_start_index": cached.get("next_start_index"),
                "starts_with": str(cached.get("starts_with") or letter),
            }

    fields = "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,RunTimeTicks,UserData,SeriesName,ParentIndexNumber,IndexNumber"
    params: dict[str, str] = {
        "IncludeItemTypes": "Series",
        "Recursive": "true",
        "SortBy": sort_by,
        "SortOrder": sort_order,
        "StartIndex": str(start),
        "Limit": str(lim),
        "Fields": fields,
    }
    if letter:
        params["NameStartsWithOrGreater"] = letter
    q = _urlparse.urlencode(params)

    candidates: list[str] = []
    if user_id:
        candidates.append(f"{base}/Users/{_urlparse.quote(user_id)}/Items?{q}")
    candidates.append(f"{base}/Items?{q}")

    rows, total = _catalog_page(candidates, token=token, generation=generation)

    items = [_normalize_catalog_item(it, base=base, token=token) for it in rows]
    items = [x for x in items if str(x.get("item_id") or "").strip()]
    next_start: int | None = None
    if start + len(items) < total:
        next_start = start + len(items)

    out = {
        "items": items,
        "count": total if total > 0 else len(items),
        "sort": sort_key,
        "start_index": start,
        "limit": lim,
        "next_start_index": next_start,
        "starts_with": letter,
    }
    _catalog_cache_set(cache_key, out, epoch=epoch, ttl_sec=_catalog_ttl_sec("search"))
    _mark_catalog_ok()
    return out


def list_series_seasons(series_id: str, *, refresh: bool = False) -> dict[str, object]:
    sid = str(series_id or "").strip()
    epoch = catalog_epoch()
    base, token, user_id, generation = _catalog_request_inputs()
    if not sid or not base:
        return {"series_id": sid, "seasons": [], "count": 0}

    cache_key = f"series_seasons:{base}:{user_id}:{sid}"
    if not refresh:
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            _mark_catalog_ok()
            seasons = cached.get("seasons") if isinstance(cached.get("seasons"), list) else []
            return {
                "series_id": str(cached.get("series_id") or sid),
                "seasons": [_attach_thumb(dict(x)) for x in seasons if isinstance(x, dict)],
                "count": int(cached.get("count") or len(seasons)),
            }

    timeout = float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5"))
    seasons_raw = _fetch_series_seasons(
        base=base,
        series_id=sid,
        user_id=user_id,
        timeout=timeout,
        token=token,
        generation=generation,
    )
    seasons: list[dict[str, object]] = []
    for row in seasons_raw:
        if not isinstance(row, dict):
            continue
        num = _safe_int(row.get("season_number"))
        season_id_out = str(row.get("season_id") or "").strip()
        title = f"Season {num}" if num is not None else "Season"
        thumb_target = season_id_out or sid
        thumb = ""
        if thumb_target and base:
            thumb = f"{base}/Items/{_urlparse.quote(thumb_target)}/Images/Primary"
            q: dict[str, str] = {}
            if token:
                q["api_key"] = token
            if q:
                thumb = f"{thumb}?{_urlparse.urlencode(q)}"
        seasons.append(
            _attach_thumb(
                {
                    "series_id": sid,
                    "season_id": season_id_out,
                    "season_number": num,
                    "title": title,
                    "subtitle": f"{title}",
                    "thumbnail": thumb,
                }
            )
        )
    seasons.sort(key=lambda x: _safe_int(x.get("season_number")) or 0)
    out = {"series_id": sid, "seasons": seasons, "count": len(seasons)}
    _catalog_cache_set(cache_key, out, epoch=epoch, ttl_sec=_catalog_ttl_sec("detail"))
    _mark_catalog_ok()
    return out


def list_series_episodes(
    series_id: str,
    *,
    season_id: str = "",
    season_number: int | None = None,
    refresh: bool = False,
    user_id_override: str = "",
) -> dict[str, object]:
    sid = str(series_id or "").strip()
    epoch = catalog_epoch()
    base, token, user_id, generation = _catalog_request_inputs()
    user_id = str(user_id_override or user_id or "").strip()
    if not sid or not base:
        return {
            "series_id": sid,
            "season_id": str(season_id or "").strip(),
            "season_number": season_number,
            "episodes": [],
            "count": 0,
        }

    seas_id = str(season_id or "").strip()
    seas_num = _safe_int(season_number)
    explicit_season_filter = bool(seas_id) or (seas_num is not None)
    cache_key = (
        f"series_eps:{base}:{user_id}:{sid}:{seas_id}:{seas_num if seas_num is not None else ''}"
    )
    if not refresh:
        cached = _catalog_cache_get(cache_key)
        if isinstance(cached, dict):
            _mark_catalog_ok()
            eps = cached.get("episodes") if isinstance(cached.get("episodes"), list) else []
            return {
                "series_id": str(cached.get("series_id") or sid),
                "season_id": str(cached.get("season_id") or seas_id),
                "season_number": _safe_int(cached.get("season_number")),
                "episodes": [_attach_thumb(dict(x)) for x in eps if isinstance(x, dict)],
                "count": int(cached.get("count") or len(eps)),
            }

    fields = "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,RunTimeTicks,UserData,SeriesName,ParentIndexNumber,IndexNumber,MediaStreams,DefaultAudioStreamIndex,DefaultSubtitleStreamIndex"
    timeout = float(os.getenv("RELAYTV_JELLYFIN_ITEM_TIMEOUT_SEC", "5"))

    rows: list[dict[str, object]] = []
    if seas_id:
        rows = _fetch_series_episodes_for_season(
            base=base,
            series_id=sid,
            season_id=seas_id,
            user_id=user_id,
            fields=fields,
            timeout=timeout,
            token=token,
            generation=generation,
        )
    elif seas_num is not None:
        rows = _fetch_series_episodes_for_season_number(
            base=base,
            series_id=sid,
            season_number=int(seas_num),
            user_id=user_id,
            fields=fields,
            timeout=timeout,
            token=token,
            generation=generation,
        )
    else:
        uid = _urlparse.quote(user_id) if user_id else ""
        fields_q = _urlparse.quote(fields)
        candidates: list[str] = []
        if uid:
            candidates.append(
                f"{base}/Shows/{_urlparse.quote(sid)}/Episodes?UserId={uid}&Limit=5000&Fields={fields_q}"
            )
        candidates.append(
            f"{base}/Shows/{_urlparse.quote(sid)}/Episodes?Limit=5000&Fields={fields_q}"
        )
        for u in candidates:
            try:
                rows = _extract_items(_get_json(u, timeout=timeout, token=token, generation=generation))
                if rows:
                    break
            except Exception as e:
                _mark_catalog_error(str(e))
                continue

    episodes = [_normalize_catalog_item(it, base=base, token=token) for it in rows]
    episodes = [x for x in episodes if str(x.get("item_id") or "").strip()]
    episodes = [
        ep
        for ep in episodes
        if (not str(ep.get("series_id") or "").strip())
        or str(ep.get("series_id") or "").strip() == sid
    ]
    episodes.sort(
        key=lambda x: (
            _safe_int(x.get("season_number"))
            if _safe_int(x.get("season_number")) is not None
            else 10_000,
            _safe_int(x.get("episode_number"))
            if _safe_int(x.get("episode_number")) is not None
            else 10_000,
            str(x.get("title") or "").lower(),
        )
    )

    if explicit_season_filter and seas_num is not None:
        episodes = [ep for ep in episodes if _safe_int(ep.get("season_number")) == int(seas_num)]

    out = {
        "series_id": sid,
        "season_id": seas_id,
        "season_number": seas_num if explicit_season_filter else None,
        "episodes": episodes,
        "count": len(episodes),
    }
    _catalog_cache_set(cache_key, out, epoch=epoch, ttl_sec=_catalog_ttl_sec("detail"))
    _mark_catalog_ok()
    return out


def register_progress_provider(fn) -> None:
    global _PROGRESS_PROVIDER
    _PROGRESS_PROVIDER = fn


def register_attribution_status_provider(fn) -> None:
    """Register a read-only callable returning whether active playback is user-attributed."""
    global _ATTRIBUTION_STATUS_PROVIDER
    _ATTRIBUTION_STATUS_PROVIDER = fn


def register_user_progress_hook(fn, *, context_provider=None) -> None:
    """Register a post-progress hook (and optional pre-POST context capture) for user watch sync."""
    global _USER_PROGRESS_HOOK, _USER_PROGRESS_CONTEXT_PROVIDER
    _USER_PROGRESS_HOOK = fn
    _USER_PROGRESS_CONTEXT_PROVIDER = context_provider


def register_command_sink(fn) -> None:
    """Register the callable that executes an inbound Jellyfin command.

    Same seam as ``register_progress_provider``: this module stays transport
    and never reaches into the routes package, so the socket hands normalized
    commands back out to whoever owns playback control.
    """
    global _COMMAND_SINK
    _COMMAND_SINK = fn


@contextlib.contextmanager
def cast_catalog_scope():
    """Select cast credentials for catalog and media work in this context.

    The scope is context-local, so it covers the synchronous call chain and
    nothing else. Concurrent browser requests keep the client login.
    """
    scope = _CAST_CATALOG.set(True)
    try:
        yield
    finally:
        _CAST_CATALOG.reset(scope)


def catalog_scope_is_cast() -> bool:
    """True when the caller is running under cast credentials."""
    return bool(_CAST_CATALOG.get())


def bind_catalog_scope(fn):
    """Wrap ``fn`` so it keeps the *caller's* catalog scope on another thread.

    A ContextVar is not inherited by a thread the caller starts, so offloaded
    cast work would quietly run on the client login and build a URL the cast
    session cannot play. Bind at the hand-off point, on the calling thread::

        pool.submit(jellyfin_receiver.bind_catalog_scope(fetch), item_id)

    Binding is what captures the flag. Calling this on the worker thread
    captures the worker's own (default) scope and protects nothing.
    """
    cast = bool(_CAST_CATALOG.get())

    @functools.wraps(fn)
    def _bound(*args, **kwargs):
        scope = _CAST_CATALOG.set(cast)
        try:
            return fn(*args, **kwargs)
        finally:
            _CAST_CATALOG.reset(scope)

    return _bound


def _invoke_command_sink(
    sink,
    action: str,
    payload: dict[str, object],
    *,
    guard=None,
    command_source: str = "http_api",
) -> object:
    try:
        params = inspect.signature(sink).parameters
        accepts_source = "command_source" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except Exception:
        accepts_source = False
    if accepts_source:
        return sink(action, payload, guard=guard, command_source=command_source)
    return sink(action, payload, guard=guard)


def dispatch_command(
    action: str,
    payload: dict[str, object],
    *,
    guard=None,
    cast_scope: bool = True,
    command_source: str = "http_api",
) -> object:
    """Run a socket-sourced or service-dispatched command through the registered ingress.

    ``guard`` answers "is the connection that sent this still the live one?".
    It is re-checked at the point of effect because a command already running
    cannot be cancelled — see handle_command.
    """
    sink = _COMMAND_SINK
    if sink is None:
        raise RuntimeError("no jellyfin command sink registered")
    if cast_scope:
        with cast_catalog_scope():
            return _invoke_command_sink(
                sink, action, payload, guard=guard, command_source=command_source
            )
    return _invoke_command_sink(
        sink, action, payload, guard=guard, command_source=command_source
    )


def command_sink_registered() -> bool:
    return _COMMAND_SINK is not None


def _context_url(context: _RequestContext, path: str) -> str:
    """Build a URL without consulting mutable receiver state."""
    p = str(path or "").strip()
    if p.startswith("http://") or p.startswith("https://"):
        return p
    if not p:
        return context.server_url
    if not context.server_url:
        return p
    if not p.startswith("/"):
        p = f"/{p}"
    return f"{context.server_url}{p}"


def _context_headers(context: _RequestContext) -> dict[str, str]:
    """Control-plane authentication captured in one request context.

    The cast target keeps its own DeviceId here: capability registration and
    playback reporting must land on the session the control socket owns, not
    on the ``-client`` session catalog browsing uses.
    """
    return _emby_identity_headers(
        token=context.control_token.strip(),
        client_name=context.client_name,
        device_name=context.device_name,
        device_id=context.device_id,
        client_version=context.client_version,
    )


def _drain_post_response(resp) -> None:
    # PlayedItems and UserData can return a small JSON document. Leave larger
    # bodies to close() (which discards the connection). A read error after
    # acceptance must never trigger another POST.
    if getattr(resp, "status", None) == 200:
        try:
            resp.read(64 * 1024)
        except Exception:
            pass


def _post_json_for(
    context: _RequestContext,
    path: str,
    payload: dict,
    *,
    timeout: float = 3.0,
    invalidate_on_401: bool = True,
) -> str:
    """POST JSON using only values captured with ``context.generation``."""
    url = _context_url(context, path)
    body = json.dumps(payload).encode("utf-8")
    req = _urlrequest.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    for key, value in _context_headers(context).items():
        req.add_header(key, value)
    with _open_http(
        req,
        timeout=timeout,
        generation=context.generation,
        token_used=context.control_token,
        invalidate_on_401=invalidate_on_401,
    ) as resp:
        _drain_post_response(resp)
    return url


def _post_no_body_for(
    context: _RequestContext,
    path: str,
    *,
    timeout: float = 3.0,
    invalidate_on_401: bool = True,
) -> str:
    """POST an empty body using only values from one request context."""
    url = _context_url(context, path)
    req = _urlrequest.Request(url, data=b"", method="POST")
    for key, value in _context_headers(context).items():
        req.add_header(key, value)
    with _open_http(
        req,
        timeout=timeout,
        generation=context.generation,
        token_used=context.control_token,
        invalidate_on_401=invalidate_on_401,
    ) as resp:
        _drain_post_response(resp)
    return url


def _get_json_for(context: _RequestContext, path: str, *, timeout: float = 5.0) -> object:
    """GET JSON using only values from one request context."""
    url = _context_url(context, path)
    req = _urlrequest.Request(url, method="GET")
    for key, value in _context_headers(context).items():
        req.add_header(key, value)
    with _open_http(
        req,
        timeout=timeout,
        generation=context.generation,
        token_used=context.control_token,
    ) as resp:
        raw = (_read_bounded(resp) or b"{}").decode("utf-8", "ignore")
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def _sanitize_error_text(msg: object) -> str:
    text = str(msg or "").strip()
    if not text:
        return ""
    # Query-parameter secrets.
    text = re.sub(r"(?i)(api[_-]?key=)[^&\s]+", r"\1<redacted>", text)
    text = re.sub(r"(?i)(access[_-]?token=)[^&\s]+", r"\1<redacted>", text)
    text = re.sub(r"(?i)(refresh[_-]?token=)[^&\s]+", r"\1<redacted>", text)
    text = re.sub(
        r"(?i)(x-(?:plex|emby|mediabrowser)-token[\"']?\s*[:=]\s*[\"']?)[^&\s\"',;]+",
        r"\1<redacted>",
        text,
    )
    # Credentials embedded in a URL authority.
    text = re.sub(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s@?#]+@", r"\1<redacted>@", text)
    # Header-like/token literals.
    text = re.sub(r'(?i)(token\s*=\s*")[^"]+(")', r"\1<redacted>\2", text)
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", text)
    text = re.sub(
        r'(?i)("?(?:accesstoken|authtoken|refreshtoken)"?\s*[:=]\s*")([^"]+)(")',
        r"\1<redacted>\3",
        text,
    )
    text = re.sub(
        r'(?i)("?(?:accesstoken|authtoken|refreshtoken)"?\s*[:=]\s*)([A-Za-z0-9._~+/=-]{6,})',
        r"\1<redacted>",
        text,
    )
    return text


def _format_http_error(exc: Exception) -> str:
    if isinstance(exc, _urlerror.HTTPError):
        body = ""
        try:
            # Only the first 500 characters are ever shown, so a longer body is
            # cut off here rather than refused.
            body = (exc.read(_MAX_ERROR_BODY_BYTES) or b"").decode("utf-8", "ignore").strip()
        except Exception:
            body = ""
        if body:
            return _sanitize_error_text(f"HTTP {exc.code}: {body[:500]}")
        return _sanitize_error_text(f"HTTP {exc.code}: {exc.reason}")
    return _sanitize_error_text(str(exc))


def authenticate_once(*, _context: _RequestContext | None = None) -> dict[str, object]:
    context = _context or _request_context()
    if not context.enabled or not context.running:
        return {"ok": False, "reason": "disabled"}
    generation = context.generation
    base = context.server_url
    if not base:
        return {"ok": False, "reason": "no_server_url"}
    username = context.username
    password = context.password
    device_name = context.device_name
    device_id = context.device_id or "relaytv"
    # The browsing login must not attach a user to the shared cast device.
    if context.auth_mode == "shared_api_key":
        device_id = f"{device_id}-client"
    client_name = context.client_name
    client_version = context.client_version
    if not username or not password:
        return {"ok": False, "reason": "no_credentials"}

    url = f"{base}/Users/AuthenticateByName"
    payload = {"Username": username, "Pw": password}
    req = _urlrequest.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    # Jellyfin reads the standard Authorization header for the client-identity
    # fields (App/Device/DeviceId) and ignores X-Emby-Authorization when it's
    # the only one present. Sending X-Emby-Authorization alone leaves
    # request.App null server-side, which crashes AuthenticateByName with a
    # 400 for every login attempt regardless of credentials. Send both, as
    # _emby_identity_headers already does for catalog requests.
    safe_client = _safe_emby_header_param(client_name, "RelayTV")
    safe_device = _safe_emby_header_param(device_name, "RelayTV")
    safe_device_id = _safe_emby_header_param(device_id, "relaytv")
    safe_version = _safe_emby_header_param(client_version, "1.0")
    identity_auth = (
        f'MediaBrowser Client="{safe_client}", '
        f'Device="{safe_device}", '
        f'DeviceId="{safe_device_id}", '
        f'Version="{safe_version}"'
    )
    req.add_header("Authorization", identity_auth)
    req.add_header("X-Emby-Authorization", identity_auth)
    timeout = float(os.getenv("RELAYTV_JELLYFIN_AUTH_TIMEOUT_SEC", "5"))
    try:
        with _open_http(
            req,
            timeout=timeout,
            generation=generation,
            invalidate_on_401=False,
        ) as resp:
            raw = (_read_bounded(resp) or b"{}").decode("utf-8", "ignore")
        data = json.loads(raw) if raw.strip() else {}
        access_token = str(data.get("AccessToken") or "").strip()
        user = data.get("User") if isinstance(data.get("User"), dict) else {}
        session = data.get("SessionInfo") if isinstance(data.get("SessionInfo"), dict) else {}
        user_id = str(user.get("Id") or "").strip()
        sess_id = str(session.get("Id") or "").strip()
        if not access_token:
            raise RuntimeError("authenticate response missing AccessToken")
        global _ACCESS_TOKEN, _AUTH_USER_ID, _AUTH_SESSION_ID

        def _apply() -> None:
            # A token minted against the previous server or identity must never
            # be installed over the current one, so the check and the install
            # share one acquisition of the lock.
            global _ACCESS_TOKEN, _AUTH_USER_ID, _AUTH_SESSION_ID
            _ACCESS_TOKEN = access_token
            _AUTH_USER_ID = user_id
            _AUTH_SESSION_ID = sess_id
            _STATUS["authenticated"] = True
            _STATUS["auth_user_id"] = user_id
            _STATUS["auth_session_id"] = sess_id
            _STATUS["last_auth_ts"] = int(time.time())
            _STATUS["last_auth_ok"] = True
            _STATUS["last_auth_error"] = None
            if not _API_KEY:
                _STATUS["last_error"] = None

        if not _publish(generation, _apply):
            logger.info("jellyfin_auth_discarded reason=config_changed")
            return {"ok": False, "reason": "config_changed"}
        _catalog_cache_clear()
        return {"ok": True, "user_id": user_id, "session_id": sess_id}
    except Exception as e:
        msg = _format_http_error(e)

        def _apply_failure() -> None:
            global _ACCESS_TOKEN, _AUTH_USER_ID, _AUTH_SESSION_ID
            _ACCESS_TOKEN = ""
            _AUTH_USER_ID = ""
            _AUTH_SESSION_ID = ""
            _STATUS["authenticated"] = False
            _STATUS["auth_user_id"] = ""
            _STATUS["auth_session_id"] = ""
            _STATUS["last_auth_ts"] = int(time.time())
            _STATUS["last_auth_ok"] = False
            _STATUS["last_auth_error"] = msg
            if not _API_KEY:
                _STATUS["last_error"] = msg

        if not _publish(generation, _apply_failure):
            return {"ok": False, "reason": "config_changed"}
        _catalog_cache_clear()
        return {"ok": False, "reason": "auth_failed", "error": msg}


"""Commands advertised to the server, as ``GeneralCommandType`` members.

Jellyfin has two disjoint command enums and rejects a body that mixes them.
``Stop``/``Pause``/``Unpause``/``Seek``/``NextTrack``/``PreviousTrack`` are
``PlaystateCommand`` values and arrive over the socket as a single ``Playstate``
message, which ``PlayState`` here covers; listing them individually is a 400.

Only commands RelayTV actually executes belong here. Advertising one without a
handler puts a button on every Jellyfin remote in the house that does nothing.
"""
CAPABILITY_COMMANDS = (
    "PlayState",
    "Play",
    "PlayNext",
    "SetVolume",
    "Mute",
    "Unmute",
    "ToggleMute",
)

CAPABILITY_MEDIA_TYPES = ("Video", "Audio")


def capabilities_payload() -> dict[str, object]:
    """The ``ClientCapabilitiesDto`` body, posted unwrapped.

    Wrapping it as ``{"Capabilities": {...}}`` is accepted with a 204 and then
    bound as an all-default DTO, which silently *erases* the session's
    capabilities. Registration looked healthy for as long as that was the first
    shape tried.
    """
    return {
        "PlayableMediaTypes": list(CAPABILITY_MEDIA_TYPES),
        "SupportedCommands": list(CAPABILITY_COMMANDS),
        "SupportsMediaControl": True,
        "SupportsPersistentIdentifier": True,
    }


def _capabilities_query() -> str:
    """Query-string capabilities, addressed by the request's own session.

    The ``id`` parameter here is a *session* id, not a DeviceId. Passing the
    device id made the server reject the fallback with "Session ... not found",
    which is a 404 on every attempt. Omitting it lets the server resolve the
    session from the Authorization header, which carries this device's DeviceId.
    """
    q: list[tuple[str, str]] = []
    q.extend(("playableMediaTypes", value) for value in CAPABILITY_MEDIA_TYPES)
    q.extend(("supportedCommands", value) for value in CAPABILITY_COMMANDS)
    q.append(("supportsMediaControl", "true"))
    q.append(("supportsPersistentIdentifier", "true"))
    return _urlparse.urlencode(q, doseq=True)


def read_session_capabilities(device_id: str = "", *, timeout: float = 3.0) -> dict[str, object]:
    """Ask the server what it recorded for this device's session.

    A 204 from the capabilities POST is not evidence: the server returns one
    whether or not the body bound to anything. Only the session readback tells
    us media control is really advertised, so registration asserts on this.
    """
    context = _request_context()
    return _read_session_capabilities_for(
        context,
        device_id=str(device_id or context.device_id or "").strip(),
        timeout=timeout,
    )


def _read_session_capabilities_for(
    context: _RequestContext,
    *,
    device_id: str,
    timeout: float,
) -> dict[str, object]:
    """Read back capabilities from the same server/session just registered."""
    did = str(device_id or "").strip()
    if not did:
        return {}
    if not context.server_url:
        return {}
    rows = _get_json_for(
        context,
        f"/Sessions?deviceId={_urlparse.quote(did)}",
        timeout=timeout,
    )
    if not isinstance(rows, list):
        return {}
    for row in rows:
        if isinstance(row, dict) and str(row.get("DeviceId") or "").strip() == did:
            return row
    return {}


def register_receiver_once(*, _context: _RequestContext | None = None) -> dict[str, object]:
    context = _context or _request_context()
    if not context.enabled or not context.running:
        return {"ok": False, "reason": "disabled"}
    if not context.server_url:
        return {"ok": False, "reason": "no_server_url"}
    payload = capabilities_payload()
    # The query-string form is what older Emby builds accept; it stays as a
    # fallback so an Emby server that rejects the DTO body still registers.
    candidates: list[tuple[str, str, dict | None]] = [
        ("full", "/Sessions/Capabilities/Full", payload),
        ("caps_query", f"/Sessions/Capabilities?{_capabilities_query()}", None),
    ]
    timeout = float(os.getenv("RELAYTV_JELLYFIN_REGISTER_TIMEOUT_SEC", "3"))
    generation = context.generation
    last_err = "register_failed"
    last_name = ""
    last_url = ""
    try:
        for name, path, body in candidates:
            url = _context_url(context, path)
            try:
                if body is None:
                    _post_no_body_for(context, path, timeout=timeout)
                else:
                    _post_json_for(context, path, body, timeout=timeout)
            except Exception as e:
                last_err = _format_http_error(e)
                last_name = name
                last_url = url
                continue

            # The readback is another network round trip, so it goes before
            # the ownership check rather than between it and the publish.
            verified = _verify_registration(context, timeout=timeout)
            if verified is False:
                last_err = "server did not record media control for this session"
                last_name = name
                last_url = url
                continue

            def _apply(_verified=verified, _now=None) -> None:
                _STATUS["connected"] = True
                _STATUS["last_register_ts"] = int(time.time())
                _STATUS["last_register_ok"] = True
                _STATUS["last_register_error"] = None
                _STATUS["last_error"] = None
                _STATUS["media_control_verified"] = _verified

            if not _publish(generation, _apply):
                logger.info("jellyfin_register_discarded reason=config_changed")
                return {"ok": False, "reason": "config_changed"}
            return {"ok": True, "url": url, "method": name, "verified": verified}

        def _apply_failure() -> None:
            _STATUS["connected"] = False
            _STATUS["last_register_ts"] = int(time.time())
            _STATUS["last_register_ok"] = False
            _STATUS["last_register_error"] = f"{last_name}: {last_err}"
            _STATUS["last_error"] = f"{last_name}: {last_err}"
            _STATUS["media_control_verified"] = False

        if not _publish(generation, _apply_failure):
            return {"ok": False, "reason": "config_changed"}
        return {
            "ok": False,
            "reason": "register_failed",
            "error": f"{last_name}: {last_err}",
            "url": last_url,
        }
    except Exception as e:
        msg = _format_http_error(e)

        def _apply_exception() -> None:
            _STATUS["connected"] = False
            _STATUS["last_register_ts"] = int(time.time())
            _STATUS["last_register_ok"] = False
            _STATUS["last_register_error"] = msg
            _STATUS["last_error"] = msg

        if not _publish(generation, _apply_exception):
            return {"ok": False, "reason": "config_changed"}
        return {"ok": False, "reason": "register_failed", "error": msg}


def _verify_registration(context: _RequestContext, *, timeout: float) -> bool | None:
    """True if the server advertises media control, False if it does not.

    ``None`` means the readback itself failed — a server that hides ``/Sessions``
    behind a proxy or an Emby build shaped differently should not be treated as
    a registration failure, so the caller accepts the POST on its own terms.
    """
    try:
        session = _read_session_capabilities_for(
            context,
            device_id=context.device_id,
            timeout=timeout,
        )
    except Exception:
        return None
    if not session:
        return None
    return bool(session.get("SupportsMediaControl"))


def invalidate_registration(reason: str = "") -> None:
    """Force the next heartbeat to re-post and re-verify capabilities.

    Capabilities live in the server's in-memory session state, so a Jellyfin
    restart drops them while this device's view still says registered. The
    control socket reconnecting is the signal that the session is new: without
    this, ``_ensure_registration`` short-circuits on the stale success and the
    device reports itself castable forever while the server offers nothing.
    """
    global _REGISTER_RETRY_FAILURES, _NEXT_REGISTER_RETRY_TS
    with _LOCK:
        _STATUS["connected"] = False
        _STATUS["last_register_ok"] = None
        _STATUS["media_control_verified"] = None
        _REGISTER_RETRY_FAILURES = 0
        _NEXT_REGISTER_RETRY_TS = 0.0
        _STATUS["register_retry_failures"] = 0
        _STATUS["next_register_retry_ts"] = None
        _STATUS["last_register_reason"] = str(reason or "") or None


def _register_retry_enabled() -> bool:
    return _env_bool("RELAYTV_JELLYFIN_REGISTER_RETRY", True)


def _register_backoff_sec(failures: int) -> float:
    base = max(0.5, float(os.getenv("RELAYTV_JELLYFIN_REGISTER_RETRY_BASE_SEC", "3")))
    cap = max(base, float(os.getenv("RELAYTV_JELLYFIN_REGISTER_RETRY_MAX_SEC", "60")))
    f = max(1, int(failures))
    steps = max(0, min(f - 1, 32))
    return min(cap, base * (2**steps))


def _schedule_register_retry(
    now_ts: float,
    failures: int,
    delay_sec: float,
    *,
    generation: int | None = None,
) -> bool:
    def _apply() -> None:
        global _REGISTER_RETRY_FAILURES, _NEXT_REGISTER_RETRY_TS
        _REGISTER_RETRY_FAILURES = max(0, int(failures))
        _NEXT_REGISTER_RETRY_TS = max(0.0, float(now_ts) + max(0.0, float(delay_sec)))
        _STATUS["register_retry_failures"] = _REGISTER_RETRY_FAILURES
        _STATUS["next_register_retry_ts"] = int(_NEXT_REGISTER_RETRY_TS)
        _STATUS["last_register_backoff_sec"] = float(delay_sec)

    if generation is not None:
        return _publish(generation, _apply)
    with _LOCK:
        _apply()
    return True


def _clear_register_retry_state(*, generation: int | None = None) -> bool:
    def _apply() -> None:
        global _REGISTER_RETRY_FAILURES, _NEXT_REGISTER_RETRY_TS
        _REGISTER_RETRY_FAILURES = 0
        _NEXT_REGISTER_RETRY_TS = 0.0
        _STATUS["register_retry_failures"] = 0
        _STATUS["next_register_retry_ts"] = None
        _STATUS["last_register_backoff_sec"] = 0.0

    if generation is not None:
        return _publish(generation, _apply)
    with _LOCK:
        _apply()
    return True


def _ensure_registration(now_ts: float | None = None) -> None:
    if not _register_retry_enabled():
        return
    context = _request_context()
    if not context.enabled or not context.running:
        return
    if not context.server_url:
        return
    if not context.control_token:
        return

    now_val = float(now_ts if now_ts is not None else time.time())
    if context.next_register_retry_ts and now_val < context.next_register_retry_ts:
        return
    if context.connected and context.last_register_ok is True:
        return

    out = register_receiver_once(_context=context)
    if bool(out.get("ok")):
        _clear_register_retry_state(generation=context.generation)
        return
    if out.get("reason") == "config_changed":
        return

    failures = context.register_retry_failures + 1
    delay = _register_backoff_sec(failures)
    _schedule_register_retry(
        now_val,
        failures,
        delay,
        generation=context.generation,
    )


def _ensure_control_socket() -> None:
    """Keep the cast-target socket up. Imported late to avoid an import cycle."""
    try:
        from . import jellyfin_ws
    except Exception:
        return
    try:
        jellyfin_ws.ensure_running()
    except Exception:
        pass


def _stop_control_socket() -> None:
    try:
        from . import jellyfin_ws
    except Exception:
        return
    try:
        jellyfin_ws.stop()
    except Exception:
        pass


@contextlib.contextmanager
def _configuration_transaction(*, suspend_socket: bool):
    """Serialize a configuration mutation and invalidate work at both ends.

    Socket suspension is optional because a display-only change such as an
    operator-selected server type must invalidate detection work but does not
    require tearing down an otherwise healthy control channel.
    """
    with _TRANSACTION:
        _advance_config_generation()
        try:
            if not suspend_socket:
                yield
                return
            try:
                from . import jellyfin_ws
            except Exception:
                yield
                return
            with jellyfin_ws.suspended():
                yield
        finally:
            # This also covers an unavailable socket module and exceptions from
            # either the socket context or the configuration body.
            _advance_config_generation()


@contextlib.contextmanager
def _control_socket_suspended():
    """Run one configuration change to completion, with the socket held down.

    Two locks, because they answer different questions.

    ``_TRANSACTION`` makes the change atomic against other changes. The connect
    endpoints are sync defs, so FastAPI runs concurrent requests on real
    threads: two overlapping server switches would each install their own URL
    and token and then race their detection probes, and the slower one landing
    last leaves the new server's address beside the old server's identity.

    The socket suspension makes it atomic against the heartbeat, which would
    otherwise reopen the socket to the server being replaced. It deliberately
    does not hold the socket lifecycle lock across the body — the heartbeat
    should sail through and find the suspension flag, not block on a lock for
    the length of a network probe.
    """
    with _configuration_transaction(suspend_socket=True):
        yield


def _control_socket_status() -> dict[str, object]:
    try:
        from . import jellyfin_ws

        return jellyfin_ws.status()
    except Exception:
        return {}


def _ensure_authentication() -> None:
    if not runtime_config.snapshot().flag("RELAYTV_JELLYFIN_AUTH_ENABLED", True):
        return
    context = _request_context()
    if not context.enabled or not context.running:
        return
    if context.authenticated:
        return
    if not context.username or not context.password:
        return
    authenticate_once(_context=context)


def send_playback_start_once(payload: dict | None = None) -> dict[str, object]:
    """Report playback start to ``/Sessions/Playing``.

    Progress alone eventually populates the session, but only on the next
    heartbeat tick. Announcing the start means the phone that just cast shows
    the item as playing straight away instead of an empty remote for a few
    seconds.
    """
    context = _request_context()
    if not context.enabled or not context.running:
        return {"ok": False, "reason": "disabled"}
    body = payload if isinstance(payload, dict) else {}
    if not body:
        return {"ok": False, "reason": "no_payload"}
    generation = context.generation
    path = os.getenv("RELAYTV_JELLYFIN_PLAYING_PATH", "/Sessions/Playing")
    url = _context_url(context, path)
    if not url:
        return {"ok": False, "reason": "no_server_url"}
    try:
        _post_json_for(
            context,
            path,
            body,
            timeout=float(os.getenv("RELAYTV_JELLYFIN_PROGRESS_TIMEOUT_SEC", "3")),
        )
    except Exception as e:
        msg = _format_http_error(e)

        def _apply_failure() -> None:
            _STATUS["last_playing_ts"] = int(time.time())
            _STATUS["last_playing_ok"] = False
            _STATUS["last_playing_error"] = msg

        if not _publish(generation, _apply_failure):
            return {"ok": False, "reason": "config_changed"}
        return {"ok": False, "reason": "playing_failed", "error": msg}

    def _apply() -> None:
        _STATUS["last_playing_ts"] = int(time.time())
        _STATUS["last_playing_ok"] = True
        _STATUS["last_playing_error"] = None

    if not _publish(generation, _apply):
        return {"ok": False, "reason": "config_changed"}
    return {"ok": True}


def send_progress_payload_once(
    payload: dict | None = None,
    *,
    _context: _RequestContext | None = None,
) -> dict[str, object]:
    context = _context or _request_context()
    if not context.enabled or not context.running:
        return {"ok": False, "reason": "disabled"}
    body = payload if isinstance(payload, dict) else {}
    if not body:
        return {"ok": False, "reason": "no_payload"}
    # A post takes up to three seconds. Landing after a disconnect used to set
    # connected=True while running was already false.
    generation = context.generation
    path = os.getenv("RELAYTV_JELLYFIN_PROGRESS_PATH", "/Sessions/Playing/Progress")
    url = _context_url(context, path)
    if not url:
        return {"ok": False, "reason": "no_server_url"}
    t0 = time.monotonic()
    try:
        _post_json_for(
            context,
            path,
            body,
            timeout=float(os.getenv("RELAYTV_JELLYFIN_PROGRESS_TIMEOUT_SEC", "3")),
        )
        latency_ms = max(0, int((time.monotonic() - t0) * 1000))

        def _apply() -> None:
            _STATUS["connected"] = True
            _STATUS["last_progress_ts"] = int(time.time())
            _STATUS["last_progress_ok"] = True
            _STATUS["last_progress_error"] = None
            _STATUS["progress_success_count"] = int(_STATUS.get("progress_success_count") or 0) + 1
            _STATUS["last_progress_latency_ms"] = latency_ms
            _STATUS["last_error"] = None

        if not _publish(generation, _apply):
            return {"ok": False, "reason": "config_changed"}
        return {"ok": True, "url": url, "latency_ms": latency_ms}
    except Exception as e:
        err = _format_http_error(e)
        latency_ms = max(0, int((time.monotonic() - t0) * 1000))

        def _apply_failure() -> None:
            _STATUS["connected"] = False
            _STATUS["last_progress_ts"] = int(time.time())
            _STATUS["last_progress_ok"] = False
            _STATUS["last_progress_error"] = err
            _STATUS["progress_failure_count"] = int(_STATUS.get("progress_failure_count") or 0) + 1
            _STATUS["last_progress_latency_ms"] = latency_ms
            _STATUS["last_error"] = err

        if not _publish(generation, _apply_failure):
            return {"ok": False, "reason": "config_changed"}
        return {"ok": False, "reason": "post_failed", "error": err, "latency_ms": latency_ms}


def send_progress_once() -> dict[str, object]:
    context = _request_context()
    if not context.enabled or not context.running:
        return {"ok": False, "reason": "disabled"}
    if _PROGRESS_PROVIDER is None:
        return {"ok": False, "reason": "no_provider"}
    if not context.server_url:
        return {"ok": False, "reason": "no_server_url"}
    context_provider = _USER_PROGRESS_CONTEXT_PROVIDER
    progress_context = None
    if callable(context_provider):
        try:
            progress_context = context_provider()
        except Exception:
            progress_context = None
    payload = _PROGRESS_PROVIDER()
    res = send_progress_payload_once(
        payload if isinstance(payload, dict) else None,
        _context=context,
    )
    hook = _USER_PROGRESS_HOOK
    if isinstance(payload, dict) and payload and callable(hook):
        try:
            hook(payload, progress_context)
        except TypeError:
            try:
                hook(payload)
            except Exception:
                pass
        except Exception:
            pass
    return res


def _publish_user_watch_sync(
    generation: int, *, ok: bool, error: str | None = None
) -> bool:
    def _apply() -> None:
        _STATUS["last_user_watch_sync_ts"] = int(time.time())
        _STATUS["last_user_watch_sync_ok"] = bool(ok)
        _STATUS["last_user_watch_sync_error"] = None if ok else (error or "sync_failed")

    return _publish(generation, _apply)


def send_user_item_userdata_once(
    user_id: str,
    item_id: str,
    *,
    position_ticks: int,
    played: bool | None = None,
) -> dict[str, object]:
    """Update per-user item watch data via ``POST /UserItems/{iid}/UserData?userId={uid}``.

    Falls back cleanly to ``POST /Users/{uid}/Items/{iid}/UserData`` on HTTP
    404 or 405 for Jellyfin <10.9 and Emby servers.
    """
    uid = str(user_id or "").strip()
    iid = str(item_id or "").strip()
    if not is_server_user_id(uid) or not iid:
        return {"ok": False, "reason": "invalid_target"}
    context = _request_context()
    if not context.enabled or not context.running:
        return {"ok": False, "reason": "disabled"}
    if not context.server_url:
        return {"ok": False, "reason": "no_server_url"}
    if not context.control_token:
        return {"ok": False, "reason": "no_credentials"}
    generation = context.generation
    body: dict[str, object] = {"PlaybackPositionTicks": max(0, int(position_ticks))}
    if played is not None:
        body["Played"] = bool(played)
    timeout = float(os.getenv("RELAYTV_JELLYFIN_PROGRESS_TIMEOUT_SEC", "3"))
    primary_path = (
        f"/UserItems/{_urlparse.quote(iid, safe='')}/UserData"
        f"?{_urlparse.urlencode([('userId', uid)])}"
    )
    fallback_path = (
        f"/Users/{_urlparse.quote(uid, safe='')}/Items/{_urlparse.quote(iid, safe='')}/UserData"
    )
    try:
        try:
            _post_json_for(
                context,
                primary_path,
                body,
                timeout=timeout,
                invalidate_on_401=False,
            )
        except _urlerror.HTTPError as exc:
            if exc.code not in (404, 405):
                raise
            _post_json_for(
                context,
                fallback_path,
                body,
                timeout=timeout,
                invalidate_on_401=False,
            )
    except Exception as e:
        err = _format_http_error(e)
        if not _publish_user_watch_sync(generation, ok=False, error=err):
            return {"ok": False, "reason": "config_changed"}
        return {"ok": False, "reason": "post_failed", "error": err}
    if not _publish_user_watch_sync(generation, ok=True):
        return {"ok": False, "reason": "config_changed"}
    return {"ok": True}


def send_user_played_item_once(user_id: str, item_id: str) -> dict[str, object]:
    """Mark an item played for an attributed user via ``POST /Users/{uid}/PlayedItems/{iid}``."""
    uid = str(user_id or "").strip()
    iid = str(item_id or "").strip()
    if not is_server_user_id(uid) or not iid:
        return {"ok": False, "reason": "invalid_target"}
    context = _request_context()
    if not context.enabled or not context.running:
        return {"ok": False, "reason": "disabled"}
    if not context.server_url:
        return {"ok": False, "reason": "no_server_url"}
    if not context.control_token:
        return {"ok": False, "reason": "no_credentials"}
    generation = context.generation
    timeout = float(os.getenv("RELAYTV_JELLYFIN_STOPPED_TIMEOUT_SEC", "3"))
    played_path = (
        f"/Users/{_urlparse.quote(uid, safe='')}/PlayedItems/"
        f"{_urlparse.quote(iid, safe='')}"
    )
    try:
        _post_no_body_for(
            context,
            played_path,
            timeout=timeout,
            invalidate_on_401=False,
        )
    except Exception as e:
        err = _format_http_error(e)
        if not _publish_user_watch_sync(generation, ok=False, error=err):
            return {"ok": False, "reason": "config_changed"}
        return {"ok": False, "reason": "post_failed", "error": err}
    if not _publish_user_watch_sync(generation, ok=True):
        return {"ok": False, "reason": "config_changed"}
    return {"ok": True, "marked_played": True}


def send_playback_stopped_once(payload: dict | None = None) -> dict[str, object]:
    context = _request_context()
    if not context.enabled or not context.running:
        return {"ok": False, "reason": "disabled"}
    body = payload if isinstance(payload, dict) else {}
    if not body:
        return {"ok": False, "reason": "no_payload"}
    now_ts = time.time()
    if _stopped_duplicate_suppressed(body, now_ts):
        return {
            "ok": True,
            "reason": "duplicate_suppressed",
            "suppressed_duplicate_stopped": True,
            "window_sec": _stopped_dedupe_sec(),
        }
    generation = context.generation
    path = os.getenv("RELAYTV_JELLYFIN_STOPPED_PATH", "/Sessions/Playing/Stopped")
    url = _context_url(context, path)
    if not url:
        _release_stopped_latch(body, now_ts)
        return {"ok": False, "reason": "no_server_url"}
    t0 = time.monotonic()
    try:
        _post_json_for(
            context,
            path,
            body,
            timeout=float(os.getenv("RELAYTV_JELLYFIN_STOPPED_TIMEOUT_SEC", "3")),
        )
        latency_ms = max(0, int((time.monotonic() - t0) * 1000))

        def _apply() -> None:
            _STATUS["connected"] = True
            _STATUS["last_stopped_ts"] = int(time.time())
            _STATUS["last_stopped_ok"] = True
            _STATUS["last_stopped_error"] = None
            _STATUS["stopped_success_count"] = int(_STATUS.get("stopped_success_count") or 0) + 1
            _STATUS["last_stopped_latency_ms"] = latency_ms
            _STATUS["last_error"] = None

        if not _publish(generation, _apply):
            return {"ok": False, "reason": "config_changed"}
        return {"ok": True, "url": url, "latency_ms": latency_ms}
    except Exception as e:
        _release_stopped_latch(body, now_ts)
        err = _format_http_error(e)
        latency_ms = max(0, int((time.monotonic() - t0) * 1000))

        def _apply_failure() -> None:
            _STATUS["connected"] = False
            _STATUS["last_stopped_ts"] = int(time.time())
            _STATUS["last_stopped_ok"] = False
            _STATUS["last_stopped_error"] = err
            _STATUS["stopped_failure_count"] = int(_STATUS.get("stopped_failure_count") or 0) + 1
            _STATUS["last_stopped_latency_ms"] = latency_ms
            _STATUS["last_error"] = err

        if not _publish(generation, _apply_failure):
            return {"ok": False, "reason": "config_changed"}
        return {"ok": False, "reason": "post_failed", "error": err, "latency_ms": latency_ms}


def delete_active_encodings(
    play_session_id: str,
    *,
    device_id: str = "",
    expected_generation: int | None = None,
) -> dict:
    """Explicitly stop an active Jellyfin/Emby transcode session.

    ``POST /Sessions/Playing/Stopped`` alone only cancels encodings bound to the
    reporting session's ``DeviceId``, and fails to clean up when ``DeviceId``
    differs (e.g. ``-client`` browsing session vs cast control session).
    """
    psid = str(play_session_id or "").strip()
    if not psid:
        return {"ok": False, "reason": "missing_play_session_id"}
    context = _request_context()
    if expected_generation is not None and int(context.generation) != int(expected_generation):
        return {"ok": False, "reason": "config_changed"}
    if not context.enabled:
        return {"ok": False, "reason": "disabled"}
    if not context.server_url:
        return {"ok": False, "reason": "no_server_url"}
    target_device_id = str(device_id or "").strip() or context.device_id
    if not target_device_id:
        return {"ok": False, "reason": "missing_device_id"}
    query = _urlparse.urlencode({"deviceId": target_device_id, "playSessionId": psid})
    url = _context_url(context, f"/Videos/ActiveEncodings?{query}")
    if not url:
        return {"ok": False, "reason": "no_server_url"}
    # Prefer the browsing/catalog token when targeting a -client encoding so
    # Jellyfin accepts the teardown for that user session.
    token = context.control_token
    if target_device_id.endswith("-client") and context.catalog_token:
        token = context.catalog_token
    headers = _emby_identity_headers(
        token=token.strip(),
        client_name=context.client_name,
        device_name=context.device_name,
        device_id=target_device_id,
        client_version=context.client_version,
    )
    req = _urlrequest.Request(url, method="DELETE")
    for key, value in headers.items():
        req.add_header(key, value)
    timeout_sec = _env_float(
        "RELAYTV_JELLYFIN_STOPPED_TIMEOUT_SEC", 3.0, minimum=0.5, maximum=30.0
    )
    try:
        with _open_http(
            req,
            timeout=timeout_sec,
            generation=context.generation,
            token_used=token,
            invalidate_on_401=False,
        ):
            pass
        return {"ok": True, "device_id": target_device_id, "play_session_id": psid}
    except Exception as exc:
        return {
            "ok": False,
            "reason": "delete_failed",
            "error": _format_http_error(exc),
            "device_id": target_device_id,
            "play_session_id": psid,
        }


def _heartbeat_worker(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            _ensure_authentication()
            send_progress_once()
            _ensure_registration()
            _ensure_control_socket()
            _maybe_retry_detection()
        except Exception:
            pass
        with _LOCK:
            raw_hb = _STATUS.get("heartbeat_sec")
        hb = max(2, int(float(raw_hb or 5)))
        stop.wait(hb)


def _start_worker() -> None:
    """Start a heartbeat generation with a stop flag only it can see.

    A module-level event cannot work here: _stop_worker gives the worker one
    second to notice, a worker inside a network call outlives that, and the
    next start would clear the shared flag out from under it. Two generations
    then authenticate, register, post progress, and probe identity in
    parallel — with an event owned by the generation, a retired one stays
    retired.
    """
    global _THREAD, _STOP_EVENT
    with _THREAD_LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return
        with _LOCK:
            enabled = bool(_STATUS.get("enabled")) and bool(_STATUS.get("running"))
        if not enabled:
            return
        stop = threading.Event()
        _STOP_EVENT = stop
        _THREAD = threading.Thread(
            target=_heartbeat_worker, args=(stop,), daemon=True, name="relaytv-jellyfin-heartbeat"
        )
        _THREAD.start()


def _stop_worker() -> None:
    global _THREAD
    with _THREAD_LOCK:
        _STOP_EVENT.set()
        t = _THREAD
        _THREAD = None
    if t is not None and t.is_alive():
        t.join(timeout=1.0)
