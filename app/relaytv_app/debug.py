# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import logging
import os
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_LOGGING_CONFIGURED = False
_HOT_ACCESS_FILTER_NAME = "_relaytv_hot_access_filter"
_HOT_ACCESS_PATHS = (
    "/status",
    "/playback/state",
    "/ui/events",
    "/integrations/jellyfin/status",
)
_SLOW_REQUEST_SKIP_PREFIXES = (
    "/thumbs/",
    "/pwa/",
    "/assets/",
    "/snapshots/",
    "/favicon.ico",
    "/manifest.json",
    "/sw.js",
    # Post-live relay streams stay open for the length of the replay; that
    # is the feature working, not a slow request.
    "/postlive/",
)
_SLOW_REQUEST_SKIP_EXACT = (
    "/health",
    "/ui/events",
    "/x11/overlay/events",
)


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def _env_log_level(name: str, default: str = "INFO") -> int:
    raw = str(os.getenv(name) or default).strip().upper()
    return getattr(logging, raw, logging.INFO)


def access_logging_enabled() -> bool:
    raw = os.getenv("RELAYTV_ACCESS_LOG")
    if raw is None:
        return True
    return _truthy(raw)


def _hot_access_paths() -> tuple[str, ...]:
    raw = str(os.getenv("RELAYTV_ACCESS_LOG_HOT_PATHS") or "").strip()
    if not raw:
        return _HOT_ACCESS_PATHS
    parts = tuple(part.strip() for part in raw.split(",") if part.strip())
    return parts or _HOT_ACCESS_PATHS


def slow_request_threshold_ms() -> float:
    try:
        return max(0.0, float(os.getenv("RELAYTV_SLOW_REQUEST_MS", "250")))
    except Exception:
        return 250.0


def skip_slow_request_logging(path: str) -> bool:
    norm = str(path or "").split("?", 1)[0]
    if norm in _SLOW_REQUEST_SKIP_EXACT:
        return True
    return any(norm.startswith(prefix) for prefix in _SLOW_REQUEST_SKIP_PREFIXES)


_SENSITIVE_LOG_QUERY_KEYS = frozenset(
    {
        "access_token",
        "apikey",
        "api_key",
        "auth",
        "authorization",
        "auth_token",
        "cookie",
        "exp",
        "expire",
        "expires",
        "hdnea",
        "hdnts",
        "id_token",
        "jwt",
        "key-pair-id",
        "pass",
        "passwd",
        "password",
        "policy",
        "pwd",
        "refresh_token",
        "session_id",
        "sig",
        "signature",
        "token",
        "user",
        "username",
        "usr",
        "x-emby-token",
        "x-expires",
        "x-jellyfin-token",
        "x-mediabrowser-token",
        "x-plex-token",
        "x-signature",
    }
)
_LOG_URL_RE = re.compile(r"(?:https?|rtsps?|wss?)://[^\s<>'\"`]+", re.IGNORECASE)
_LOG_AUTH_SCHEME_RE = re.compile(r"(?i)\b(bearer|basic)\s+[^\s,'\";\]\)]+")
_LOG_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization|x-(?:plex|emby|jellyfin|mediabrowser|relaytv-overlay)-token)"
    r"(\s*[:=]\s*)[^\s,'\";\]\)]+"
)
_LOG_REL_QUERY_RE = re.compile(r"(?<![A-Za-z0-9:/])(/[A-Za-z0-9._~/-]*\?[^\s<>'\"`]+)")


def _is_sensitive_log_query_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    return (
        low in _SENSITIVE_LOG_QUERY_KEYS
        or low.startswith("x-amz-")
        or low.startswith("x-goog-")
    )


def _scrub_query_string(query: str) -> str:
    if not query:
        return query
    pairs = parse_qsl(query, keep_blank_values=True)
    changed = False
    scrubbed: list[tuple[str, str]] = []
    for key, val in pairs:
        if _is_sensitive_log_query_key(key):
            scrubbed.append((key, "REDACTED"))
            changed = True
        else:
            scrubbed.append((key, val))
    if not changed:
        return query
    return urlencode(scrubbed, doseq=True)


def _scrub_access_path(raw_path: str) -> str:
    if "?" not in raw_path:
        return raw_path
    path, query = raw_path.split("?", 1)
    scrubbed_query = _scrub_query_string(query)
    if scrubbed_query == query:
        return raw_path
    return f"{path}?{scrubbed_query}"


def _scrub_url_token(token: str) -> str:
    suffix = ""
    while token and token[-1] in ",.;!?":
        suffix = token[-1] + suffix
        token = token[:-1]
    for close, open_ in ((")", "("), ("]", "["), ("}", "{")):
        while token.endswith(close) and token.count(close) > token.count(open_):
            suffix = close + suffix
            token = token[:-1]
    try:
        parsed = urlsplit(token)
    except ValueError:
        return f"[REDACTED_URL]{suffix}"
    host = parsed.hostname or ""
    if not host:
        return f"{token}{suffix}"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        return f"[REDACTED_URL]{suffix}"
    netloc = f"{host}:{port}" if port is not None else host
    scrubbed_query = _scrub_query_string(parsed.query)
    rebuilt = urlunsplit((parsed.scheme, netloc, parsed.path, scrubbed_query, ""))
    return f"{rebuilt}{suffix}"


def _scrub_debug_message(message: object) -> str:
    text = str(message or "")
    if not text:
        return text
    text = _LOG_URL_RE.sub(lambda m: _scrub_url_token(m.group(0)), text)
    text = _LOG_REL_QUERY_RE.sub(lambda m: _scrub_access_path(m.group(1)), text)
    text = _LOG_AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", text)
    text = _LOG_AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    return text


def configure_logging() -> None:
    global _LOGGING_CONFIGURED
    if _LOGGING_CONFIGURED:
        return

    log_level = _env_log_level("RELAYTV_LOG_LEVEL", "INFO")
    access_level = _env_log_level("RELAYTV_ACCESS_LOG_LEVEL", "INFO")
    resolver_level = _env_log_level(
        "RELAYTV_RESOLVER_LOG_LEVEL", os.getenv("RELAYTV_LOG_LEVEL", "INFO")
    )

    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=log_level,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )
    else:
        root.setLevel(log_level)

    logging.getLogger("relaytv").setLevel(log_level)
    logging.getLogger("relaytv.resolver").setLevel(resolver_level)
    if debug_enabled():
        logging.getLogger("relaytv.debug").setLevel(logging.DEBUG)
    logging.getLogger("uvicorn.error").setLevel(log_level)

    access_logger = logging.getLogger("uvicorn.access")
    if access_logging_enabled():
        access_logger.setLevel(access_level)
        if not any(isinstance(flt, _RelaytvHotAccessFilter) for flt in access_logger.filters):
            access_logger.addFilter(_RelaytvHotAccessFilter())
        for handler in access_logger.handlers:
            if not getattr(handler, _HOT_ACCESS_FILTER_NAME, False):
                handler.addFilter(_RelaytvHotAccessFilter())
                setattr(handler, _HOT_ACCESS_FILTER_NAME, True)
    else:
        access_logger.disabled = True

    _LOGGING_CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    configure_logging()
    normalized = str(name or "app").strip().replace(" ", "_")
    if normalized.startswith("relaytv."):
        return logging.getLogger(normalized)
    return logging.getLogger(f"relaytv.{normalized}")


class _RelaytvHotAccessFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not access_logging_enabled():
            return False
        try:
            args = tuple(record.args or ())
            if len(args) < 5:
                return True
            method = str(args[1] or "")
            raw_path = str(args[2] or "")
            path = raw_path.split("?", 1)[0]
            status_code = int(args[4])
        except Exception:
            return True
        if method in ("GET", "HEAD") and status_code < 400 and path in _hot_access_paths():
            return False
        if isinstance(record.args, tuple) and "?" in raw_path:
            scrubbed = _scrub_access_path(raw_path)
            if scrubbed != raw_path:
                record.args = (*args[:2], scrubbed, *args[3:])
        return True


def debug_enabled(scope: str | None = None) -> bool:
    """Enable RelayTV debug logging via RELAYTV_DEBUG.

    Supported values:
      - 1/true/yes/on/all/*: enable all debug logs
      - comma-separated scopes: e.g. "youtube,resolver,player"
    """
    raw = (os.getenv("RELAYTV_DEBUG") or "").strip()
    if not raw:
        return False

    low = raw.lower()
    if _truthy(low) or low in ("all", "*"):
        return True

    wanted = {part.strip().lower() for part in low.split(",") if part.strip()}
    if not wanted:
        return False
    if scope is None:
        return True
    return scope.strip().lower() in wanted


def debug_log(scope: str, message: str) -> None:
    if not debug_enabled(scope):
        return
    logger = get_logger(f"debug.{scope}")
    if logger.getEffectiveLevel() > logging.DEBUG:
        logging.getLogger("relaytv.debug").setLevel(logging.DEBUG)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    logger.debug("[%s] %s", ts, _scrub_debug_message(message))
