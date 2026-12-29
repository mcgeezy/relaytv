# SPDX-License-Identifier: GPL-3.0-only
"""Unified multi-server media browse, latency tracking, and cross-source deduplication."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import base64
import copy
from dataclasses import dataclass, field
from functools import lru_cache, partial
import hashlib
import hmac
import json
import os
import re
import threading
import time
from typing import Any
from urllib import error as _urlerror
from urllib import parse as _urlparse
from urllib import request as _urlrequest
import uuid

from fastapi import HTTPException

from .. import (
    config,
    device_identity,
    media_identity,
    playback_service,
    player,
    public_media,
    state,
    url_boundary,
    video_profile,
)
from ..debug import get_logger
from ..thumb_cache import attach_local_thumbnail
from . import jellyfin_receiver, jellyfin_service, plex_auth, plex_service
from .plex_client import (
    MAX_BINARY_RESPONSE_BYTES, SAFE_IMAGE_TYPES,
    PlexBinaryResponse, PlexClient, PlexError, PlexStreamResponse,
)

logger = get_logger("browse_service")

MEDIA_SERVERS_FILE = "media_servers.json"
MEDIA_SERVERS_VERSION = 1
SERVER_TYPES = {"jellyfin", "emby", "plex"}
ITEM_ID_PREFIX = "ms~"
CUSTOM_STREAM_TTL_SEC = 6 * 3600

_ORIG_URLOPEN = _urlrequest.urlopen
_CUSTOM_STREAM_SECRET = os.urandom(32)
_CUSTOM_PLEX_ARTWORK_PATH_RE = re.compile(
    r"^/library/(metadata/[0-9]+/(thumb|art|banner|clearLogo|theme)(/[0-9]+)?|arts/[0-9]+|thumbs/[0-9]+)$"
)

_STORE_LOCK = threading.RLock()
_STORE_CACHE: tuple[tuple, dict[str, Any]] | None = None
_LATENCY_LOCK = threading.RLock()
_SERIES_GROUP_LOCK = threading.RLock()
_CUSTOM_AUTH_LOCK = threading.RLock()

# server_id -> {"latency_ms": float | None, "connected": bool, "last_checked_ts": int | None, "last_error": str, "server_name": str}
_SERVER_METRICS: dict[str, dict[str, Any]] = {}

# canonical_series_id (winning item_id) -> list of (server_id, raw_series_id, title, year)
_SERIES_GROUPS: dict[str, list[tuple[str, str, str, str]]] = {}

# canonical_item_id (winning item_id) -> merged deduplication overlay fields
_DEDUPED_ITEMS: dict[str, dict[str, Any]] = {}
# dedupe_key -> every cached winning reference, including randomized Plex aliases.
_DEDUPE_KEY_TO_ITEM_IDS: dict[str, set[str]] = {}
MAX_DEDUPED_ITEMS = 512
MAX_SERIES_GROUPS = MAX_DEDUPED_ITEMS

# server_id -> {"access_token": str, "user_id": str, "authenticated_at": float}
_CUSTOM_JF_SESSIONS: dict[str, dict[str, Any]] = {}


def _servers_path() -> str:
    return state._state_path(MEDIA_SERVERS_FILE)


def _empty_store() -> dict[str, Any]:
    return {
        "version": MEDIA_SERVERS_VERSION,
        "servers": [],
        "enabled_plex_machine_ids": [],
    }


def load_servers_store() -> dict[str, Any]:
    global _STORE_CACHE
    with _STORE_LOCK:
        path = _servers_path()
        try:
            stat = os.stat(path)
        except OSError:
            _STORE_CACHE = None
            return _empty_store()
        stamp = (path, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        if _STORE_CACHE is not None and _STORE_CACHE[0] == stamp:
            return copy.deepcopy(_STORE_CACHE[1])
        _STORE_CACHE = None
        raw = state._load_json(path, None)
        if not isinstance(raw, dict):
            return _empty_store()
        servers = raw.get("servers") if isinstance(raw.get("servers"), list) else []
        plex_ids = (
            raw.get("enabled_plex_machine_ids")
            if isinstance(raw.get("enabled_plex_machine_ids"), list)
            else []
        )
        doc = {
            "version": MEDIA_SERVERS_VERSION,
            "servers": [s for s in servers if isinstance(s, dict)],
            "enabled_plex_machine_ids": [
                str(x).strip() for x in plex_ids if str(x or "").strip()
            ],
        }
        _STORE_CACHE = stamp, doc
        return copy.deepcopy(doc)


def save_servers_store(payload: dict[str, Any]) -> None:
    global _STORE_CACHE
    with _STORE_LOCK:
        path = _servers_path()
        doc = {
            "version": MEDIA_SERVERS_VERSION,
            "servers": [
                copy.deepcopy(s)
                for s in (payload.get("servers") or [])
                if isinstance(s, dict)
            ],
            "enabled_plex_machine_ids": [
                str(x).strip()
                for x in (payload.get("enabled_plex_machine_ids") or [])
                if str(x or "").strip()
            ],
        }
        state._atomic_write_json(path, doc)
        _STORE_CACHE = None
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def encode_item_id(server_id: str, raw_id: str) -> str:
    sid = str(server_id or "").strip()
    rid = str(raw_id or "").strip()
    if not sid or not rid:
        return rid
    if rid.startswith((ITEM_ID_PREFIX, "ms2~")):
        return rid
    # Keep new IDs safe in a single URL path segment. Accept the original ms~
    # format when decoding so existing browser selections remain usable.
    payload = json.dumps([sid, rid], separators=(",", ":")).encode("utf-8")
    return "ms2~" + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_item_id(item_id: str) -> tuple[str, str]:
    raw = str(item_id or "").strip()
    if raw.startswith("ms2~"):
        try:
            encoded = raw[4:]
            sid, rid = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            if isinstance(sid, str) and isinstance(rid, str) and sid and rid:
                return sid, rid
        except (ValueError, TypeError, UnicodeError):
            pass
    if raw.startswith(ITEM_ID_PREFIX):
        rest = raw[len(ITEM_ID_PREFIX) :]
        parts = rest.split("~", 1)
        if len(parts) == 2 and parts[0] and parts[1]:
            return parts[0].strip(), parts[1].strip()
    return "jf_primary", raw


def _safe_error(exc: object) -> str:
    """Exception text fit for a log line: upstream errors quote request URLs."""
    return jellyfin_receiver._sanitize_error_text(exc)


def _record_latency(
    server_id: str,
    latency_ms: float | None,
    *,
    connected: bool = True,
    error: str = "",
    server_name: str = "",
) -> None:
    with _LATENCY_LOCK:
        prev = _SERVER_METRICS.get(server_id) or {}
        smoothed = latency_ms
        prev_lat = prev.get("latency_ms")
        if latency_ms is not None and isinstance(prev_lat, (int, float)) and prev_lat > 0:
            smoothed = round((float(prev_lat) * 0.35) + (float(latency_ms) * 0.65), 1)
        elif latency_ms is not None:
            smoothed = round(float(latency_ms), 1)
        else:
            smoothed = prev_lat if connected else None
        _SERVER_METRICS[server_id] = {
            "latency_ms": smoothed,
            "connected": bool(connected),
            "last_checked_ts": int(time.time()),
            "last_error": jellyfin_receiver._sanitize_error_text(error),
            "server_name": str(server_name or prev.get("server_name") or "").strip(),
        }


def get_server_metrics(server_id: str) -> dict[str, Any]:
    with _LATENCY_LOCK:
        return dict(_SERVER_METRICS.get(server_id) or {})


def _normalize_title_key(title: object) -> str:
    raw = str(title or "").strip().lower()
    if not raw:
        return ""
    # Strip trailing year in parentheses if embedded in title
    raw = re.sub(r"\(\s*(?:19|20)\d{2}\s*\)\s*$", "", raw).strip()
    return re.sub(r"[^a-z0-9]+", "", raw)


def _safe_int(val: object) -> int | None:
    try:
        if val is None or val == "":
            return None
        return int(val)
    except (TypeError, ValueError):
        return None


def _safe_float(val: object) -> float | None:
    try:
        if val is None or val == "":
            return None
        return float(val)
    except (TypeError, ValueError):
        return None


def _extract_year(val: object) -> str:
    if val is None:
        return ""
    txt = str(val).strip()
    m = re.search(r"\b((?:19|20)\d{2})\b", txt)
    return m.group(1) if m else ""


def _public_server_entry(entry: dict[str, Any]) -> dict[str, Any]:
    sid = str(entry.get("id") or "").strip()
    enabled = bool(entry.get("enabled", True))
    metrics = get_server_metrics(sid)
    lat = metrics.get("latency_ms")
    if lat is None and entry.get("latency_ms") is not None:
        lat = entry.get("latency_ms")
    if not enabled:
        connected = False
        lat = None
        last_error = ""
    elif sid in {"jf_primary", "plex_primary"}:
        if not bool(entry.get("connected", False)):
            connected = False
        elif metrics.get("connected") is False:
            connected = False
        else:
            connected = True
        last_error = str(metrics.get("last_error") or entry.get("last_error") or "") if not connected else ""
    else:
        connected = metrics.get("connected")
        if connected is None:
            connected = bool(entry.get("connected", False))
        last_error = str(metrics.get("last_error") or entry.get("last_error") or "") if not connected else ""
    # Entries can also carry an error recorded by another module.
    last_error = jellyfin_receiver._sanitize_error_text(last_error)
    return {
        "id": sid,
        "name": str(entry.get("name") or metrics.get("server_name") or sid),
        "type": str(entry.get("type") or "jellyfin").lower(),
        "origin": str(entry.get("origin") or "custom"),
        "server_url": str(entry.get("server_url") or ""),
        "enabled": enabled,
        "connected": bool(connected),
        "latency_ms": round(float(lat), 1) if isinstance(lat, (int, float)) else None,
        "last_checked_ts": metrics.get("last_checked_ts") if enabled else None,
        "last_error": last_error,
        "username": str(entry.get("username") or ""),
        "user_id": str(entry.get("user_id") or ""),
        "machine_id": str(entry.get("machine_id") or ""),
        "has_password": bool(entry.get("password") or entry.get("has_password")),
        "has_api_key": bool(entry.get("api_key") or entry.get("has_api_key")),
        "has_token": bool(entry.get("token") or entry.get("has_token")),
    }


def _collect_configured_servers(*, include_disabled: bool = True) -> list[dict[str, Any]]:
    """Return all configured servers across primary settings, linked Plex, and custom store."""
    out: list[dict[str, Any]] = []
    settings = state.get_settings() if hasattr(state, "get_settings") else {}
    store = load_servers_store()

    # 1. Primary Jellyfin / Emby from jellyfin_receiver / settings
    try:
        jf_st = jellyfin_receiver.status()
    except Exception:
        jf_st = {}
    jf_url = str(
        jf_st.get("server_url") or settings.get("jellyfin_server_url") or ""
    ).strip()
    if "jellyfin_enabled" in settings:
        jf_enabled = bool(settings.get("jellyfin_enabled")) and bool(jf_st.get("enabled", True))
    else:
        jf_enabled = bool(jf_st.get("enabled"))
    jf_type = str(
        jf_st.get("server_type") or settings.get("jellyfin_server_type") or "jellyfin"
    ).strip().lower()
    if jf_type not in {"jellyfin", "emby"}:
        jf_type = "jellyfin"
    if jf_url or jf_enabled:
        jf_connected = bool(
            jf_enabled
            and jf_st.get("running")
            and (jf_st.get("connected") or jf_st.get("authenticated") or jf_st.get("catalog_ready"))
        )
        jf_latest_ok_ts = max(
            int(jf_st.get("last_heartbeat_ts") or 0),
            int(jf_st.get("last_auth_ts") or 0),
            int(jf_st.get("last_register_ts") or 0),
            int(jf_st.get("catalog_last_ok_ts") or 0),
        )
        if not jf_connected:
            with _LATENCY_LOCK:
                _SERVER_METRICS.pop("jf_primary", None)
        elif not jf_st.get("last_error"):
            with _LATENCY_LOCK:
                prev_m = _SERVER_METRICS.get("jf_primary") or {}
                if prev_m.get("connected") is False and jf_latest_ok_ts >= int(prev_m.get("last_checked_ts") or 0):
                    _SERVER_METRICS.pop("jf_primary", None)
        brand = "Emby" if jf_type == "emby" else "Jellyfin"
        product_name = str(jf_st.get("server_product_name") or "").strip()
        entry = {
            "id": "jf_primary",
            "_browse_ready": bool(
                jf_st.get("enabled") and jf_st.get("running")
                and str(jf_st.get("server_url") or "").strip()
            ),
            "name": product_name or f"{brand} (Primary)",
            "type": jf_type,
            "origin": "primary",
            "server_url": jf_url,
            "enabled": jf_enabled,
            "connected": jf_connected,
            "last_error": str(jf_st.get("last_error") or ""),
            "username": str(jf_st.get("auth_user") or settings.get("jellyfin_username") or ""),
            "user_id": str(jf_st.get("catalog_user_id") or settings.get("jellyfin_user_id") or ""),
            "has_password": bool(jf_st.get("auth_user_configured")),
            "has_api_key": bool(jf_st.get("api_key_configured")),
        }
        if include_disabled or jf_enabled:
            out.append(entry)

    # 2. Primary Plex server (and any additional enabled Plex servers from linked account)
    plex_enabled = bool(settings.get("plex_enabled", False))
    try:
        plex_st = plex_auth.auth_manager.status()
    except Exception:
        plex_st = {}
    plex_linked = bool(plex_st.get("linked"))
    selected_server = plex_st.get("server") if isinstance(plex_st.get("server"), dict) else {}
    primary_machine_id = str(selected_server.get("machine_id") or "").strip()
    if plex_linked and primary_machine_id:
        plex_connected = bool(plex_enabled and plex_st.get("server_selected"))
        if not plex_connected:
            with _LATENCY_LOCK:
                _SERVER_METRICS.pop("plex_primary", None)
        entry = {
            "id": "plex_primary",
            "_browse_ready": bool(plex_st.get("enabled") and plex_st.get("server_selected")),
            "name": f"{selected_server.get('name') or 'Plex'} (Primary)",
            "type": "plex",
            "origin": "primary",
            "server_url": str(selected_server.get("server_url") or ""),
            "machine_id": primary_machine_id,
            "enabled": plex_enabled,
            "connected": bool(plex_enabled and plex_st.get("server_selected")),
            "has_token": True,
        }
        if include_disabled or plex_enabled:
            out.append(entry)

    # Additional custom servers from media_servers.json
    for raw in store.get("servers") or []:
        if not isinstance(raw, dict):
            continue
        sid = str(raw.get("id") or "").strip()
        stype = str(raw.get("type") or "jellyfin").strip().lower()
        if not sid or stype not in SERVER_TYPES:
            continue
        enabled = bool(raw.get("enabled", True))
        if not include_disabled and not enabled:
            continue
        url = str(raw.get("server_url") or "").strip().rstrip("/")
        out.append(
            {
                "id": sid,
                "name": str(raw.get("name") or f"{stype.title()} Server").strip(),
                "type": stype,
                "origin": "custom",
                "server_url": url,
                "enabled": enabled,
                "connected": bool(get_server_metrics(sid).get("connected", bool(url))),
                "username": str(raw.get("username") or "").strip(),
                "password": str(raw.get("password") or ""),
                "api_key": str(raw.get("api_key") or "").strip(),
                "token": str(raw.get("token") or "").strip(),
                "user_id": str(raw.get("user_id") or "").strip(),
                "machine_id": str(raw.get("machine_id") or "").strip(),
            }
        )

    return out


def _sort_public_servers(servers: list[dict[str, Any]]) -> None:
    servers.sort(
        key=lambda s: (
            not bool(s.get("enabled")),
            not bool(s.get("connected")),
            float(s["latency_ms"]) if isinstance(s.get("latency_ms"), (int, float)) else 999999.0,
            str(s.get("name") or ""),
        )
    )


def list_servers_public() -> dict[str, Any]:
    servers = [_public_server_entry(s) for s in _collect_configured_servers(include_disabled=True)]
    _sort_public_servers(servers)
    return {
        "ok": True,
        "servers": servers,
        "connected_count": sum(1 for s in servers if s.get("enabled") and s.get("connected")),
        "enabled_count": sum(1 for s in servers if s.get("enabled")),
    }


def _clear_dedupe_caches() -> None:
    with _PREFIX_LOCK:
        _PREFIXES.clear()
    with _SERIES_GROUP_LOCK:
        _SERIES_GROUPS.clear()
        _DEDUPED_ITEMS.clear()
        _DEDUPE_KEY_TO_ITEM_IDS.clear()


def _parsed_origin(parsed: url_boundary.ParsedUrl) -> tuple[str, str, int]:
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _try_url_origin(raw_url: object) -> tuple[str, str, int] | None:
    parsed = url_boundary.parse_url(raw_url)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return _parsed_origin(parsed)


def _normalize_custom_server_url_and_origin(
    raw_url: object,
) -> tuple[str, tuple[str, str, int]]:
    raw = str(raw_url or "").strip()
    if not raw or not (raw.startswith("http://") or raw.startswith("https://")):
        raise ValueError("Valid http:// or https:// server_url is required")
    parsed = url_boundary.parse_url(raw)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Valid http:// or https:// server_url is required")
    if parsed.username or parsed.password:
        raise ValueError("Server URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("Server URL must not contain query parameters or fragments")
    if url_boundary.is_forbidden_ip_literal(
        parsed.hostname
    ) or url_boundary.has_forbidden_resolved_address(parsed.hostname):
        raise ValueError("Forbidden server address")
    clean_path = (parsed.path or "").rstrip("/")
    normalized = _urlparse.urlunsplit((parsed.scheme, parsed.netloc, clean_path, "", ""))
    return normalized, _parsed_origin(parsed)


def _custom_server_playback_active(server_id: str) -> bool:
    sid = str(server_id or "").strip()
    if not sid or sid in {"jf_primary", "plex_primary"}:
        return False
    with state.SESSION_LOCK:
        session_state = str(getattr(state, "SESSION_STATE", "") or "").strip().lower()
        if session_state not in {"playing", "paused"}:
            return False
        now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        if not now:
            return False
        if str(now.get("browse_server_id") or "").strip() == sid:
            return True
        plex_iid = str(now.get("plex_item_id") or "").strip()
        if plex_iid.startswith(("ms2~", "ms~")):
            dec_srv, _dec_val = decode_item_id(plex_iid)
            if dec_srv == sid:
                return True
        parsed_jf = media_identity.parse_jellyfin_sentinel_url(now.get("url"))
        if isinstance(parsed_jf, dict) and str(parsed_jf.get("server_id") or "").strip() == sid:
            return True
        return False


_RESERVED_CUSTOM_SERVER_IDS = frozenset(
    {"item", "external", "jf_primary", "jellyfin_primary", "plex_primary"}
)


def upsert_custom_server(data: dict[str, Any]) -> dict[str, Any]:
    stype = str(data.get("type") or "jellyfin").strip().lower()
    if stype not in SERVER_TYPES:
        raise ValueError("Server type must be jellyfin, emby, or plex")
    server_url, new_origin = _normalize_custom_server_url_and_origin(data.get("server_url"))
    name = str(data.get("name") or "").strip() or f"{stype.title()} ({server_url})"
    sid = str(data.get("id") or "").strip()
    if sid and sid.lower() in _RESERVED_CUSTOM_SERVER_IDS:
        raise ValueError(f"Server id {sid!r} is reserved")
    enabled = bool(data.get("enabled", True))

    with _STORE_LOCK:
        store = load_servers_store()
        servers = list(store.get("servers") or [])
        existing_idx = next(
            (i for i, s in enumerate(servers) if str(s.get("id") or "") == sid),
            -1,
        )
        prev = servers[existing_idx] if existing_idx >= 0 else {}
        if not sid:
            sid = f"srv_{uuid.uuid4().hex[:8]}"

        prev_origin = _try_url_origin(prev.get("server_url")) if existing_idx >= 0 else None
        origin_changed = existing_idx >= 0 and prev_origin != new_origin

        password = str(data.get("password") or "")
        if not password and not bool(data.get("clear_password")) and not origin_changed:
            password = str(prev.get("password") or "")

        api_key = str(data.get("api_key") or "").strip()
        if not api_key and not bool(data.get("clear_api_key")) and not origin_changed:
            api_key = str(prev.get("api_key") or "").strip()

        token = str(data.get("token") or "").strip()
        if not token and not bool(data.get("clear_token")) and not origin_changed:
            token = str(prev.get("token") or "").strip()

        record = {
            "id": sid,
            "name": name[:80],
            "type": stype,
            "server_url": server_url,
            "enabled": enabled,
            "username": str(data.get("username") if "username" in data else prev.get("username") or "").strip(),
            "password": password,
            "api_key": api_key,
            "token": token,
            "user_id": str(data.get("user_id") if "user_id" in data else prev.get("user_id") or "").strip(),
            "machine_id": str(data.get("machine_id") if "machine_id" in data else prev.get("machine_id") or "").strip(),
        }
        if existing_idx >= 0:
            destructive_change = bool(
                origin_changed
                or not enabled
                or stype != str(prev.get("type") or "jellyfin").strip().lower()
                or (bool(data.get("clear_password")) and bool(prev.get("password")))
                or (bool(data.get("clear_api_key")) and bool(prev.get("api_key")))
                or (bool(data.get("clear_token")) and bool(prev.get("token")))
                or str(record.get("username") or "") != str(prev.get("username") or "")
                or str(record.get("password") or "") != str(prev.get("password") or "")
                or str(record.get("api_key") or "") != str(prev.get("api_key") or "")
                or str(record.get("token") or "") != str(prev.get("token") or "")
            )
            if destructive_change and _custom_server_playback_active(sid):
                raise HTTPException(
                    status_code=409,
                    detail="Stop playback from this server before changing its connection or credentials",
                )
            servers[existing_idx] = record
        else:
            servers.append(record)
        store["servers"] = servers
        save_servers_store(store)

    with _CUSTOM_AUTH_LOCK:
        _CUSTOM_JF_SESSIONS.pop(sid, None)
    _clear_dedupe_caches()

    probe_single_server(record)
    return _public_server_entry(record)


def delete_custom_server(server_id: str) -> bool:
    sid = str(server_id or "").strip()
    if not sid or sid in {"jf_primary", "plex_primary"}:
        return False
    with _STORE_LOCK:
        store = load_servers_store()
        existing = list(store.get("servers") or [])
        before = len(existing)
        remaining = [s for s in existing if str(s.get("id") or "") != sid]
        if len(remaining) == before:
            return False
        if _custom_server_playback_active(sid):
            raise HTTPException(
                status_code=409,
                detail="Stop playback from this server before deleting it",
            )
        store["servers"] = remaining
        save_servers_store(store)
    with _LATENCY_LOCK:
        _SERVER_METRICS.pop(sid, None)
    with _CUSTOM_AUTH_LOCK:
        _CUSTOM_JF_SESSIONS.pop(sid, None)
    _clear_dedupe_caches()
    return True


def _custom_jf_device_id() -> str:
    try:
        raw_id = device_identity.device_id()
    except Exception:
        raw_id = ""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(raw_id or "")).strip("-")
    return f"relaytv-browse-{cleaned}" if cleaned else "relaytv-browse"


def _custom_jf_headers(token: str = "") -> dict[str, str]:
    auth = (
        f'MediaBrowser Client="RelayTV", Device="RelayTV", '
        f'DeviceId="{_custom_jf_device_id()}", Version="1.0"'
    )
    headers = {
        "Accept": "application/json",
        "Authorization": auth,
        "X-Emby-Authorization": auth,
    }
    if token:
        headers["X-Emby-Token"] = token
        headers["X-MediaBrowser-Token"] = token
    return headers


class _SameOriginCustomJfRedirectHandler(_urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = _urlparse.urljoin(req.full_url, str(newurl or ""))
        orig_parsed = url_boundary.parse_url(req.full_url)
        next_parsed = url_boundary.parse_url(resolved)
        if (
            orig_parsed is None
            or next_parsed is None
            or next_parsed.scheme not in {"http", "https"}
            or not next_parsed.hostname
            or url_boundary.is_forbidden_ip_literal(next_parsed.hostname)
            or url_boundary.has_forbidden_resolved_address(next_parsed.hostname)
            or _parsed_origin(orig_parsed) != _parsed_origin(next_parsed)
        ):
            raise _urlerror.HTTPError(
                req.full_url, code, "Cross-origin redirect blocked", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


_CUSTOM_JF_OPENER = url_boundary.safe_http_opener(_SameOriginCustomJfRedirectHandler())


def _open_custom_jf_request(req: _urlrequest.Request, *, timeout: float):
    if not url_boundary.is_syntactically_allowed_outbound_http_url(req.full_url):
        raise _urlerror.URLError("Blocked unsafe custom server target")
    if _urlrequest.urlopen is not _ORIG_URLOPEN:
        if not url_boundary.is_allowed_outbound_http_url(req.full_url):
            raise _urlerror.URLError("Blocked unsafe custom server target")
        return _urlrequest.urlopen(req, timeout=timeout)
    return _CUSTOM_JF_OPENER.open(req, timeout=timeout)


def _custom_jf_get_json(url: str, *, token: str = "", timeout: float = 5.0) -> Any:
    req = _urlrequest.Request(url, method="GET")
    for k, v in _custom_jf_headers(token).items():
        req.add_header(k, v)
    with _open_custom_jf_request(req, timeout=timeout) as resp:
        raw = (jellyfin_receiver._read_bounded(resp) or b"{}").decode("utf-8", "ignore")
    return json.loads(raw) if raw.strip() else {}


def _custom_jf_post_json(
    url: str,
    body: dict[str, Any] | None = None,
    *,
    token: str = "",
    timeout: float = 5.0,
) -> Any:
    raw_body = json.dumps(body if isinstance(body, dict) else {}).encode("utf-8")
    req = _urlrequest.Request(url, data=raw_body, method="POST")
    for k, v in _custom_jf_headers(token).items():
        req.add_header(k, v)
    req.add_header("Content-Type", "application/json")
    with _open_custom_jf_request(req, timeout=timeout) as resp:
        raw = jellyfin_receiver._read_bounded(resp).decode("utf-8", "ignore")
    return json.loads(raw) if raw.strip() else {}


def _custom_jf_delete(
    url: str,
    *,
    token: str = "",
    timeout: float = 3.0,
) -> None:
    req = _urlrequest.Request(url, method="DELETE")
    for k, v in _custom_jf_headers(token).items():
        req.add_header(k, v)
    with _open_custom_jf_request(req, timeout=timeout):
        return


_CUSTOM_REAUTH_LOCKS: dict[str, threading.Lock] = {}


def _custom_server_reauth_lock(server_id: str) -> threading.Lock:
    sid = str(server_id or "").strip() or "_default"
    with _CUSTOM_AUTH_LOCK:
        lock = _CUSTOM_REAUTH_LOCKS.get(sid)
        if lock is None:
            lock = threading.Lock()
            _CUSTOM_REAUTH_LOCKS[sid] = lock
        return lock


def _invalidate_custom_jf_session(server_id: str) -> bool:
    sid = str(server_id or "").strip()
    if not sid:
        return False
    with _CUSTOM_AUTH_LOCK:
        return _CUSTOM_JF_SESSIONS.pop(sid, None) is not None


def _call_custom_jf_with_reauth(server: dict[str, Any], fn: Any) -> tuple[Any, str, str, str]:
    """Call ``fn(base, token, uid)``; on HTTP 401 coalesce re-login per server and retry once."""
    sid = str(server.get("id") or "").strip()
    base, token, uid = _resolve_custom_jf_auth(server)
    if not base:
        return None, "", "", ""
    try:
        return fn(base, token, uid), base, token, uid
    except _urlerror.HTTPError as exc:
        if int(getattr(exc, "code", 0) or 0) != 401:
            raise
        reauth_lock = _custom_server_reauth_lock(sid)
        with reauth_lock:
            with _CUSTOM_AUTH_LOCK:
                cached = _CUSTOM_JF_SESSIONS.get(sid)
            if (
                isinstance(cached, dict)
                and cached.get("base") == base
                and cached.get("token")
                and str(cached.get("token") or "") != token
            ):
                base = str(cached.get("base") or base)
                token = str(cached.get("token") or token)
                uid = str(cached.get("user_id") or uid)
            else:
                had_cached = _invalidate_custom_jf_session(sid)
                has_creds = bool(
                    str(server.get("username") or "").strip()
                    and str(server.get("password") or "")
                )
                if not (had_cached or has_creds):
                    raise
                base, token, uid = _resolve_custom_jf_auth(server)
                if not base:
                    raise
        try:
            exc.close()
        except Exception:
            pass
        return fn(base, token, uid), base, token, uid


def _resolve_custom_jf_auth(server: dict[str, Any]) -> tuple[str, str, str]:
    """Return (base_url, token, user_id) for a custom Jellyfin/Emby server."""
    sid = str(server.get("id") or "")
    base = str(server.get("server_url") or "").strip().rstrip("/")
    api_key = str(server.get("api_key") or server.get("token") or "").strip()
    user_id = str(server.get("user_id") or "").strip()
    username = str(server.get("username") or "").strip()
    password = str(server.get("password") or "")

    with _CUSTOM_AUTH_LOCK:
        cached = _CUSTOM_JF_SESSIONS.get(sid)
        if isinstance(cached, dict) and cached.get("base") == base:
            tok = str(cached.get("token") or api_key).strip()
            uid = str(cached.get("user_id") or user_id).strip()
            if tok:
                return base, tok, uid

    token = api_key
    if username and password and base:
        auth_url = f"{base}/Users/AuthenticateByName"
        body = json.dumps({"Username": username, "Pw": password}).encode("utf-8")
        req = _urlrequest.Request(auth_url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        identity = (
            f'MediaBrowser Client="RelayTV", Device="RelayTV", '
            f'DeviceId="{_custom_jf_device_id()}", Version="1.0"'
        )
        req.add_header("Authorization", identity)
        req.add_header("X-Emby-Authorization", identity)
        try:
            with _open_custom_jf_request(req, timeout=4.0) as resp:
                raw = (jellyfin_receiver._read_bounded(resp) or b"{}").decode("utf-8", "ignore")
            data = json.loads(raw) if raw.strip() else {}
            if isinstance(data, dict):
                token = str(data.get("AccessToken") or token).strip()
                user_obj = data.get("User") if isinstance(data.get("User"), dict) else {}
                user_id = str(user_obj.get("Id") or user_id).strip()
        except Exception as exc:
            logger.debug("custom_jf_auth_failed server=%s err=%s", sid, _safe_error(exc))

    if token and not user_id and base:
        try:
            users = _custom_jf_get_json(f"{base}/Users", token=token, timeout=3.5)
            if isinstance(users, list) and users and isinstance(users[0], dict):
                user_id = str(users[0].get("Id") or "").strip()
        except Exception:
            pass

    if token:
        with _CUSTOM_AUTH_LOCK:
            _CUSTOM_JF_SESSIONS[sid] = {
                "base": base,
                "token": token,
                "user_id": user_id,
                "ts": time.time(),
            }
    return base, token, user_id


def probe_single_server(server: dict[str, Any]) -> dict[str, Any]:
    sid = str(server.get("id") or "").strip()
    stype = str(server.get("type") or "jellyfin").strip().lower()
    base = str(server.get("server_url") or "").strip().rstrip("/")
    if not server.get("enabled", True):
        with _LATENCY_LOCK:
            _SERVER_METRICS.pop(sid, None)
        return _public_server_entry(server)

    t0 = time.perf_counter()
    try:
        if sid == "jf_primary":
            st = jellyfin_receiver.status()
            base_url = str(st.get("server_url") or base).strip().rstrip("/")
            if not base_url:
                raise RuntimeError("server_url not configured")
            _base, token, _uid, _generation = jellyfin_receiver._catalog_request_inputs()
            info = _custom_jf_get_json(
                f"{base_url}/System/Info/Public", token=token, timeout=3.5
            )
            dt = (time.perf_counter() - t0) * 1000.0
            sname = str(
                (info.get("ServerName") if isinstance(info, dict) else "")
                or server.get("name")
                or ""
            ).strip()
            _record_latency(sid, dt, connected=True, server_name=sname)
        elif sid == "plex_primary":
            session = plex_auth.auth_manager.selected_server_session()
            identity = session.client.get("/identity")
            dt = (time.perf_counter() - t0) * 1000.0
            container = (
                identity.get("MediaContainer") if isinstance(identity, dict) else {}
            )
            _record_latency(
                sid,
                dt,
                connected=True,
                server_name=str(server.get("name") or ""),
                error="" if isinstance(container, dict) else "",
            )
        elif stype in {"jellyfin", "emby"}:
            base_url, token, _uid = _resolve_custom_jf_auth(server)
            if not base_url:
                raise RuntimeError("server_url not configured")
            info = _custom_jf_get_json(
                f"{base_url}/System/Info/Public", token=token, timeout=3.5
            )
            dt = (time.perf_counter() - t0) * 1000.0
            sname = str(
                (info.get("ServerName") if isinstance(info, dict) else "")
                or server.get("name")
                or ""
            ).strip()
            _record_latency(sid, dt, connected=True, server_name=sname)
        elif stype == "plex":
            token = str(server.get("token") or server.get("api_key") or "").strip()
            client = PlexClient(base, token=token, identity=plex_auth.auth_manager.identity)
            client.get("/identity")
            dt = (time.perf_counter() - t0) * 1000.0
            _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
    except Exception as exc:
        _record_latency(sid, None, connected=False, error=str(exc))
    return _public_server_entry(server)


# Per-request timeouts do not bound a page load: one server call can chain
# several requests, a re-login, and pagination, and a body that trickles in
# resets the socket timeout with every byte.
_FANOUT_TIMEOUT_SEC = 8.0
# Only while no server at all has answered. Giving up at the first deadline
# would then protect nobody and turn a slow library into an empty one.
_FANOUT_FIRST_RESULT_TIMEOUT_SEC = 30.0
_FANOUT_MAX_WORKERS = 32


def _fan_out(
    calls: list[tuple[str, Callable[[], Any]]], *, operation: str, record_timeout: bool = True
) -> list[Any]:
    """Run one call per server and return what arrived in time, in call order.

    A server past the deadline is left to finish on its own thread; its result
    is dropped and the page is built from the servers that did answer.
    """
    if not calls:
        return []
    # One worker per server: sharing a smaller pool would queue a healthy
    # server behind hung ones, which is the stall this exists to prevent.
    pool = ThreadPoolExecutor(
        max_workers=min(_FANOUT_MAX_WORKERS, len(calls)), thread_name_prefix="relaytv-browse"
    )
    try:
        futures = [(sid, pool.submit(call)) for sid, call in calls]
        started = time.monotonic()
        done, pending = wait([fut for _sid, fut in futures], timeout=_FANOUT_TIMEOUT_SEC)
        if pending and not done:
            remaining = _FANOUT_FIRST_RESULT_TIMEOUT_SEC - (time.monotonic() - started)
            done, pending = wait(
                pending, timeout=max(0.0, remaining), return_when=FIRST_COMPLETED
            )
        results: list[Any] = []
        for sid, fut in futures:
            if fut in pending:
                logger.warning("browse_server_timeout server=%s operation=%s", sid, operation)
                if record_timeout:
                    _record_latency(
                        sid, None, connected=False, error="Media server took too long to respond"
                    )
                continue
            try:
                results.append(fut.result())
            except Exception as exc:
                logger.debug(
                    "browse_fanout_failed server=%s operation=%s err=%s",
                    sid,
                    operation,
                    _safe_error(exc),
                )
        return results
    finally:
        # Never wait here: joining the workers would restore the stall.
        pool.shutdown(wait=False, cancel_futures=True)


def probe_all_servers(server_id: str = "") -> dict[str, Any]:
    servers = _collect_configured_servers(include_disabled=True)
    targets = [
        s
        for s in servers
        if (not server_id or str(s.get("id") or "") == server_id) and bool(s.get("enabled", True))
    ]
    _fan_out(
        [(str(s.get("id") or ""), partial(probe_single_server, s)) for s in targets],
        operation="probe",
    )
    summary = list_servers_public()
    target_ids = {str(server.get("id") or "") for server in targets}
    results = [server for server in summary["servers"] if server["id"] in target_ids]
    matched_result = next((server for server in results if server["id"] == server_id), None)
    if matched_result is None and server_id:
        matched_result = next(
            (server for server in summary["servers"] if server["id"] == server_id),
            None,
        )
    return {
        **summary,
        "results": results,
        "result": matched_result,
    }


def _browse_ready(server: dict[str, Any]) -> bool:
    if not server.get("enabled", True):
        return False
    return bool(server.get("_browse_ready", str(server.get("server_url") or "").strip()))


def _active_servers() -> list[dict[str, Any]]:
    """Return enabled servers that are configured for browsing, ordered by lowest latency."""
    servers = _collect_configured_servers(include_disabled=False)
    ready: list[dict[str, Any]] = []
    for s in servers:
        sid = str(s.get("id") or "")
        if not _browse_ready(s):
            continue
        metrics = get_server_metrics(sid)
        s_copy = dict(s)
        s_copy["latency_ms"] = metrics.get("latency_ms")
        s_copy["connected"] = metrics.get("connected", s.get("connected", True))
        ready.append(s_copy)

    ready.sort(
        key=lambda s: (
            float(s["latency_ms"]) if isinstance(s.get("latency_ms"), (int, float)) else 5000.0,
            0 if s.get("origin") == "primary" else 1,
            str(s.get("id") or ""),
        )
    )
    return ready


def status_summary() -> dict[str, Any]:
    servers = []
    active = 0
    best_latency = None
    for server in _collect_configured_servers(include_disabled=True):
        entry = _public_server_entry(server)
        servers.append(entry)
        if _browse_ready(server):
            active += 1
            lat = entry["latency_ms"]
            if lat is not None:
                best_latency = lat if best_latency is None else min(best_latency, lat)
    _sort_public_servers(servers)
    return {
        "ok": True,
        "enabled": active > 0,
        "connected": active > 0,
        "active_server_count": active,
        "best_latency_ms": best_latency,
        "servers": servers,
    }


def _tag_item_source(
    item: dict[str, Any],
    server: dict[str, Any],
    *,
    latency_ms: float | None = None,
) -> dict[str, Any]:
    out = dict(item)
    sid = str(server.get("id") or "jf_primary").strip()
    stype = str(server.get("type") or "jellyfin").strip().lower()
    sname = str(server.get("name") or stype.title()).strip()
    raw_id = str(out.get("raw_item_id") or out.get("item_id") or out.get("id") or "").strip()
    if not raw_id:
        return out
    out["raw_item_id"] = raw_id
    out["item_id"] = encode_item_id(sid, raw_id)
    if out.get("series_id") and not str(out["series_id"]).startswith((ITEM_ID_PREFIX, "ms2~")):
        out["raw_series_id"] = str(out["series_id"])
        out["series_id"] = encode_item_id(sid, str(out["series_id"]))
    lat = latency_ms if latency_ms is not None else get_server_metrics(sid).get("latency_ms")
    rounded_lat = round(float(lat), 1) if isinstance(lat, (int, float)) else None
    out["source_id"] = sid
    out["server_id"] = sid
    out["source_type"] = stype
    out["server_type"] = stype
    out["source_name"] = sname
    out["server_name"] = sname
    out["source_latency_ms"] = rounded_lat
    out["latency_ms"] = rounded_lat
    base_lib = str(out.get("library_name") or "").strip()
    if not base_lib or base_lib == sname:
        out["library_name"] = sname
    elif base_lib.startswith((f"{sname} · ", f"{sname} (+")):
        out["library_name"] = base_lib
    else:
        out["library_name"] = f"{sname} · {base_lib}"
    return out


def _adapt_plex_item(
    pitem: dict[str, Any],
    server: dict[str, Any],
    *,
    latency_ms: float | None = None,
) -> dict[str, Any]:
    raw_type = str(pitem.get("type") or "").strip().lower()
    item_type = "series" if raw_type == "show" else raw_type
    raw_id = str(pitem.get("id") or pitem.get("item_id") or "").strip()
    title = str(pitem.get("title") or "Untitled").strip()
    subtitle = str(pitem.get("subtitle") or "").strip()
    year = _extract_year(pitem.get("year")) or _extract_year(subtitle)
    series_name = ""
    season_num = _safe_int(pitem.get("parent_index"))
    episode_num = _safe_int(pitem.get("index"))

    if item_type == "episode":
        # Plex subtitle is "Series Name · S01 E02"
        parts = [p.strip() for p in subtitle.split("·") if p.strip()]
        if parts and not re.match(r"^S\d+\s*E\d+$", parts[0], re.I):
            series_name = parts[0]
        ep_code = ""
        if season_num is not None and episode_num is not None:
            ep_code = f"S{season_num:02d}E{episode_num:02d}"
        ep_title = title
        display_title = series_name or ep_title
        sub_parts = [p for p in (ep_code, ep_title if ep_title != display_title else "") if p]
        subtitle = " · ".join(sub_parts)
        title = display_title
    elif item_type == "movie":
        subtitle = f"Movie · {year}" if year else "Movie"
    elif item_type == "series":
        subtitle = f"Series · {year}" if year else "Series"

    duration_ms = _safe_int(pitem.get("duration_ms")) or 0
    offset_ms = _safe_int(pitem.get("view_offset_ms")) or 0
    runtime_sec = round(duration_ms / 1000.0, 1) if duration_ms > 0 else None
    resume_pos = round(offset_ms / 1000.0, 1) if offset_ms > 0 else None
    progress = _safe_float(pitem.get("progress")) or 0.0
    poster = str(pitem.get("poster_url") or pitem.get("thumbnail") or "").strip()
    backdrop = str(pitem.get("backdrop_url") or poster or "").strip()

    versions = pitem.get("versions") if isinstance(pitem.get("versions"), list) else []
    first_ver = versions[0] if versions and isinstance(versions[0], dict) else {}
    audio_streams = [
        {
            "index": idx,
            "id": str(tr.get("id") or ""),
            "language": str(tr.get("language") or tr.get("language_code") or ""),
            "display": str(tr.get("label") or ""),
            "codec": str(tr.get("codec") or ""),
            "is_default": bool(tr.get("default")),
        }
        for idx, tr in enumerate(first_ver.get("audio_tracks") or [])
        if isinstance(tr, dict)
    ]
    subtitle_streams = [
        {
            "index": idx,
            "id": str(tr.get("id") or ""),
            "language": str(tr.get("language") or tr.get("language_code") or ""),
            "display": str(tr.get("label") or ""),
            "codec": str(tr.get("codec") or ""),
            "is_default": bool(tr.get("default")),
        }
        for idx, tr in enumerate(first_ver.get("subtitle_tracks") or [])
        if isinstance(tr, dict)
    ]

    normalized: dict[str, Any] = {
        "item_id": raw_id,
        "title": title,
        "subtitle": subtitle,
        "type": item_type,
        "series_name": series_name or (title if item_type == "series" else ""),
        "series_id": str(pitem.get("series_id") or ""),
        "thumbnail": poster,
        "poster": poster,
        "backdrop": backdrop,
        "year": year,
        "runtime_sec": runtime_sec,
        "resume_pos": resume_pos,
        "progress_percent": runtime_sec and round(progress, 2) or round(progress, 2),
        "is_played": bool(pitem.get("watched")),
        "is_favorite": False,
        "overview": str(pitem.get("summary") or pitem.get("overview") or "").strip(),
        "season_number": season_num if item_type in {"episode", "season"} else None,
        "episode_number": episode_num if item_type == "episode" else None,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
        "versions": versions,
        **(
            {"_sort_title": str(pitem.get("_sort_title") or "").strip()}
            if pitem.get("_sort_title")
            else {}
        ),
    }
    return _tag_item_source(normalized, server, latency_ms=latency_ms)


def _dedupe_key_for_item(item: dict[str, Any]) -> str:
    itype = str(item.get("type") or "").strip().lower()
    if itype == "show":
        itype = "series"
    tmdb_id = _safe_int(item.get("tmdb_id"))
    if itype in {"movie", "series"} and tmdb_id:
        return f"{itype}:tmdb:{tmdb_id}"
    if itype == "episode":
        s_name = _normalize_title_key(item.get("series_name") or item.get("title"))
        s_num = _safe_int(item.get("season_number"))
        e_num = _safe_int(item.get("episode_number"))
        if s_name and s_num is not None and e_num is not None:
            return f"episode:{s_name}:s{s_num}:e{e_num}"
    title_key = _normalize_title_key(item.get("title"))
    if not title_key:
        return f"id:{item.get('item_id')}"
    year = _extract_year(item.get("year")) or _extract_year(item.get("subtitle"))
    if itype in {"movie", "series"}:
        return f"{itype}:{title_key}:{year}" if year else f"{itype}:{title_key}"
    return f"{itype}:{title_key}:{year}"


def _resolve_item_latency_and_source(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    sid = str(out.get("source_id") or out.get("server_id") or "").strip()
    if not sid and str(out.get("item_id") or "").startswith((ITEM_ID_PREFIX, "ms2~")):
        sid, _ = decode_item_id(str(out.get("item_id") or ""))
    stype = str(out.get("source_type") or out.get("server_type") or "").strip().lower()
    sname = str(out.get("source_name") or out.get("server_name") or "").strip()
    lat = out.get("source_latency_ms")
    if not isinstance(lat, (int, float)):
        lat = out.get("latency_ms")
    if not isinstance(lat, (int, float)) and sid:
        lat = get_server_metrics(sid).get("latency_ms")
    rounded_lat = round(float(lat), 1) if isinstance(lat, (int, float)) else None
    if sid:
        out["source_id"] = sid
        out["server_id"] = sid
    if stype:
        out["source_type"] = stype
        out["server_type"] = stype
    if sname:
        out["source_name"] = sname
        out["server_name"] = sname
    out["source_latency_ms"] = rounded_lat
    out["latency_ms"] = rounded_lat
    return out


@dataclass(eq=False)
class _DedupeGroup:
    """Copies of one title, with the facts that decide who else may join."""

    key: str
    items: list[dict[str, Any]] = field(default_factory=list)
    source_ids: set[str] = field(default_factory=set)
    tmdb_ids: set[int] = field(default_factory=set)
    years: set[str] = field(default_factory=set)
    lookups: set[tuple[str, ...]] = field(default_factory=set)

    def accepts(self, *, source_id: str, tmdb_id: int | None, year: str) -> bool:
        # One server lists each title once, so a second entry from it is a
        # different thing: a remake, another cut, or a namesake.
        if source_id and source_id in self.source_ids:
            return False
        if tmdb_id and self.tmdb_ids:
            return tmdb_id in self.tmdb_ids
        return not year or not self.years or year in self.years


class _DedupeBucket:
    """Groups sharing one lookup key, in the order they were first seen."""

    def __init__(self) -> None:
        self.groups: list[_DedupeGroup] = []
        # Per source, how many leading groups already hold a copy from it.
        # Sources are only ever added to a group, so this never moves back and
        # a server with thousands of same-titled videos stays linear.
        self._leading_full: dict[str, int] = {}

    def find(self, *, source_id: str, tmdb_id: int | None, year: str) -> _DedupeGroup | None:
        start = 0
        if source_id:
            start = self._leading_full.get(source_id, 0)
            while start < len(self.groups) and source_id in self.groups[start].source_ids:
                start += 1
            self._leading_full[source_id] = start
        for index in range(start, len(self.groups)):
            group = self.groups[index]
            if group.accepts(source_id=source_id, tmdb_id=tmdb_id, year=year):
                return group
        return None


def _primary_plex_item_paths(items: list[dict[str, Any]]) -> dict[str, str]:
    """Map primary Plex references to the stable item path behind each one.

    Those references are encrypted with a fresh nonce for every response, so
    one movie listed in two hubs arrives under two different ids.
    """
    raw_ids = {
        decode_item_id(str(it.get("item_id") or ""))[1]
        for it in items
        if str(it.get("source_id") or "") == "plex_primary"
    }
    raw_ids.discard("")
    if len(raw_ids) < 2:
        return {}
    catalog = plex_service.catalog_service
    try:
        session = catalog.auth_manager.selected_server_session()
    except Exception:
        return {}
    paths: dict[str, str] = {}
    for raw_id in raw_ids:
        try:
            paths[raw_id] = str(catalog._resolve(session, raw_id, expected_kind="item")["path"])
        except Exception:
            continue
    return paths


def _group_duplicate_items(items: list[dict[str, Any]]) -> list[_DedupeGroup]:
    groups: list[_DedupeGroup] = []
    by_identity: dict[tuple[str, str, str], _DedupeGroup] = {}
    buckets: dict[tuple[str, ...], _DedupeBucket] = {}
    used_keys: dict[str, int] = {}
    plex_paths = _primary_plex_item_paths(items)

    for item in items:
        itype = str(item.get("type") or "").strip().lower()
        if itype == "show":
            itype = "series"
        sid = str(item.get("source_id") or "").strip()
        key = _dedupe_key_for_item(item)
        raw_id = decode_item_id(str(item.get("item_id") or ""))[1]
        if sid == "plex_primary":
            # An unreadable reference cannot prove two entries differ.
            raw_id = plex_paths.get(raw_id) or f"unresolved:{key}"
        identity = (sid, itype, raw_id)
        tmdb_id = _safe_int(item.get("tmdb_id")) or None
        # Also index by title so copies lacking a year or tmdb_id still match.
        lookups: list[tuple[str, ...]] = [("key", key)]
        year = ""
        if itype in {"movie", "series"}:
            year = _extract_year(item.get("year")) or _extract_year(item.get("subtitle"))
            title_norm = _normalize_title_key(item.get("title"))
            if title_norm:
                lookups.append(("title", itype, title_norm))

        group = by_identity.get(identity) if raw_id else None
        if group is None:
            for lookup in lookups:
                bucket = buckets.get(lookup)
                if bucket is not None:
                    group = bucket.find(source_id=sid, tmdb_id=tmdb_id, year=year)
                if group is not None:
                    break
        if group is None:
            # Distinct titles can share a key; each needs its own overlay slot.
            seen = used_keys.get(key, 0)
            used_keys[key] = seen + 1
            group = _DedupeGroup(key=f"{key}#{seen}" if seen else key)
            groups.append(group)

        if sid:
            group.source_ids.add(sid)
        if tmdb_id:
            group.tmdb_ids.add(tmdb_id)
        if year:
            group.years.add(year)
        group.items.append(item)
        if raw_id:
            by_identity.setdefault(identity, group)
        for lookup in lookups:
            if lookup not in group.lookups:
                group.lookups.add(lookup)
                buckets.setdefault(lookup, _DedupeBucket()).groups.append(group)
    return groups


def deduplicate_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate items across servers, selecting the lowest-latency server's copy."""
    groups = _group_duplicate_items(
        [_resolve_item_latency_and_source(it) for it in items if isinstance(it, dict)]
    )
    registered: set[str] = set()

    deduped: list[dict[str, Any]] = []
    for group in groups:
        k = group.key
        candidates = group.items
        if len(candidates) == 1:
            single = dict(candidates[0])
            single["source_count"] = 1
            single["duplicate_count"] = 1
            if str(single.get("type") or "").lower() == "series":
                _register_series_group(single["item_id"], candidates)
            with _SERIES_GROUP_LOCK:
                _DEDUPED_ITEMS.pop(single["item_id"], None)
                previous_ids = _DEDUPE_KEY_TO_ITEM_IDS.pop(k, set())
                # A namesake may hold this key now and have held another last
                # time; what this pass already registered is current.
                for previous_id in previous_ids - registered:
                    _DEDUPED_ITEMS.pop(previous_id, None)
            deduped.append(single)
            continue

        # Sort candidates by lowest source_latency_ms
        sorted_cands = sorted(
            candidates,
            key=lambda c: (
                float(c["source_latency_ms"])
                if isinstance(c.get("source_latency_ms"), (int, float))
                else 999999.0,
                0 if str(c.get("source_id") or "").endswith("_primary") else 1,
            ),
        )
        winner = dict(sorted_cands[0])
        # Merge best resume_pos / progress across copies so user never loses watch progress
        best_resume = _safe_float(winner.get("resume_pos")) or 0.0
        best_progress = _safe_float(winner.get("progress_percent")) or 0.0
        for alt in sorted_cands[1:]:
            alt_res = _safe_float(alt.get("resume_pos")) or 0.0
            alt_prog = _safe_float(alt.get("progress_percent")) or 0.0
            if alt_res > best_resume:
                best_resume = alt_res
            if alt_prog > best_progress:
                best_progress = alt_prog
            for name in ("overview", "year", "runtime_sec", "backdrop", "poster", "thumbnail"):
                if not winner.get(name) and alt.get(name):
                    winner[name] = alt[name]
        if best_resume > 0:
            winner["resume_pos"] = best_resume
        if best_progress > 0:
            winner["progress_percent"] = round(best_progress, 2)

        unique_sources = []
        seen_sids: set[str] = set()
        for c in sorted_cands:
            sid = str(c.get("source_id") or "")
            if sid and sid not in seen_sids:
                seen_sids.add(sid)
                unique_sources.append(
                    {
                        "source_id": sid,
                        "source_name": c.get("source_name"),
                        "source_type": c.get("source_type"),
                        "latency_ms": c.get("source_latency_ms"),
                        "item_id": c.get("item_id"),
                    }
                )
        winner["source_count"] = len(unique_sources)
        winner["duplicate_count"] = len(unique_sources)
        winner["alternate_sources"] = unique_sources
        if len(unique_sources) > 1:
            winner["library_name"] = (
                f"{winner.get('source_name')} (+{len(unique_sources) - 1} more)"
            )
        if str(winner.get("type") or "").lower() == "series":
            _register_series_group(winner["item_id"], sorted_cands)
        _register_deduped_item(winner, dedupe_key=k)
        registered.add(str(winner.get("item_id") or ""))
        deduped.append(winner)

    return deduped


def _register_deduped_item(winner: dict[str, Any], *, dedupe_key: str = "") -> None:
    winning_id = str(winner.get("item_id") or "").strip()
    if not winning_id:
        return
    overlay = {
        "_dedupe_key": dedupe_key,
        "resume_pos": winner.get("resume_pos"),
        "progress_percent": winner.get("progress_percent"),
        "source_count": winner.get("source_count", 1),
        "duplicate_count": winner.get("duplicate_count", 1),
        "alternate_sources": copy.deepcopy(winner.get("alternate_sources") or []),
        "library_name": winner.get("library_name"),
        "overview": winner.get("overview"),
        "year": winner.get("year"),
        "runtime_sec": winner.get("runtime_sec"),
        "backdrop": winner.get("backdrop"),
        "poster": winner.get("poster"),
        "thumbnail": winner.get("thumbnail"),
    }
    with _SERIES_GROUP_LOCK:
        if dedupe_key:
            _DEDUPE_KEY_TO_ITEM_IDS.setdefault(dedupe_key, set()).add(winning_id)
        _DEDUPED_ITEMS[winning_id] = overlay
        while len(_DEDUPED_ITEMS) > MAX_DEDUPED_ITEMS:
            oldest_id = next(iter(_DEDUPED_ITEMS))
            oldest = _DEDUPED_ITEMS.pop(oldest_id)
            oldest_key = str(oldest.get("_dedupe_key") or "")
            aliases = _DEDUPE_KEY_TO_ITEM_IDS.get(oldest_key)
            if aliases is not None:
                aliases.discard(oldest_id)
                if not aliases:
                    _DEDUPE_KEY_TO_ITEM_IDS.pop(oldest_key, None)


def _apply_deduped_item_overlay(item: dict[str, Any]) -> dict[str, Any]:
    winning_id = str(item.get("item_id") or "").strip()
    if not winning_id:
        return item
    with _SERIES_GROUP_LOCK:
        overlay = _DEDUPED_ITEMS.get(winning_id)
    if not isinstance(overlay, dict):
        return item
    out = dict(item)
    cur_res = _safe_float(out.get("resume_pos")) or 0.0
    ov_res = _safe_float(overlay.get("resume_pos")) or 0.0
    if ov_res > cur_res:
        out["resume_pos"] = ov_res
    cur_prog = _safe_float(out.get("progress_percent")) or 0.0
    ov_prog = _safe_float(overlay.get("progress_percent")) or 0.0
    if ov_prog > cur_prog:
        out["progress_percent"] = ov_prog
    if int(overlay.get("duplicate_count") or 1) > 1:
        out["source_count"] = int(overlay["source_count"])
        out["duplicate_count"] = int(overlay["duplicate_count"])
        out["alternate_sources"] = copy.deepcopy(overlay.get("alternate_sources") or [])
        if overlay.get("library_name"):
            out["library_name"] = overlay["library_name"]
    for name in ("overview", "year", "runtime_sec", "backdrop", "poster", "thumbnail"):
        if not out.get(name) and overlay.get(name):
            out[name] = overlay[name]
    return out


def _register_series_group(winning_id: str, candidates: list[dict[str, Any]]) -> None:
    members: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for c in candidates:
        sid = str(c.get("source_id") or "jf_primary").strip()
        rid = str(c.get("raw_item_id") or decode_item_id(str(c.get("item_id") or ""))[1]).strip()
        title = str(c.get("title") or "").strip()
        year = str(c.get("year") or "").strip()
        if sid and rid and (sid, rid) not in seen:
            seen.add((sid, rid))
            members.append((sid, rid, title, year))
    if members:
        with _SERIES_GROUP_LOCK:
            _SERIES_GROUPS.pop(winning_id, None)
            _SERIES_GROUPS[winning_id] = members
            while len(_SERIES_GROUPS) > MAX_SERIES_GROUPS:
                oldest_id = next(iter(_SERIES_GROUPS))
                _SERIES_GROUPS.pop(oldest_id, None)


def _fetch_server_home_buckets(
    server: dict[str, Any],
    *,
    limit: int,
    refresh: bool,
) -> dict[str, list[dict[str, Any]]] | None:
    buckets: dict[str, list[dict[str, Any]]] = {
        "continue_watching_movies": [],
        "continue_watching_tv": [],
        "recently_added_movies": [],
        "recently_added_tv": [],
    }
    sid = str(server.get("id") or "")
    stype = str(server.get("type") or "jellyfin").lower()
    t0 = time.perf_counter()

    try:
        if sid == "jf_primary":
            payload = jellyfin_receiver.get_home_rows(limit=limit, refresh=refresh)
            dt = (time.perf_counter() - t0) * 1000.0
            _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
            rows = payload.get("rows") if isinstance(payload, dict) else []
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                rid = str(row.get("id") or "").strip().lower()
                raw_items = row.get("items") if isinstance(row.get("items"), list) else []
                tagged = [
                    _tag_item_source(it, server, latency_ms=dt)
                    for it in raw_items
                    if isinstance(it, dict)
                ]
                if rid == "continue_watching":
                    for it in tagged:
                        t = str(it.get("type") or "").lower()
                        if t == "movie":
                            buckets["continue_watching_movies"].append(it)
                        elif t in {"episode", "series"}:
                            buckets["continue_watching_tv"].append(it)
                elif rid == "next_up":
                    for it in tagged:
                        buckets["continue_watching_tv"].append(it)
                elif rid == "movies":
                    for it in tagged:
                        buckets["recently_added_movies"].append(it)
                        if (_safe_float(it.get("resume_pos")) or 0.0) > 0 and not it.get("is_played"):
                            buckets["continue_watching_movies"].append(it)
                elif rid == "shows":
                    for it in tagged:
                        buckets["recently_added_tv"].append(it)
                        if (_safe_float(it.get("resume_pos")) or 0.0) > 0 and not it.get("is_played"):
                            buckets["continue_watching_tv"].append(it)
                elif rid == "recently_added":
                    for it in tagged:
                        t = str(it.get("type") or "").lower()
                        if t == "movie":
                            buckets["recently_added_movies"].append(it)
                        elif t in {"series", "episode"}:
                            buckets["recently_added_tv"].append(it)
            return buckets

        if sid == "plex_primary" or stype == "plex":
            if sid == "plex_primary":
                home_data = plex_service.catalog_service.home(limit=limit)
                dt = (time.perf_counter() - t0) * 1000.0
                _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
                rows = home_data.get("rows") if isinstance(home_data, dict) else []
            else:
                rows, dt = _custom_plex_home(server, limit=limit)
                _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))

            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                rtitle = str(row.get("title") or "").lower()
                rid = str(row.get("id") or "").lower()
                raw_items = row.get("items") if isinstance(row.get("items"), list) else []
                adapted = [
                    _adapt_plex_item(it, server, latency_ms=dt)
                    for it in raw_items
                    if isinstance(it, dict)
                ]
                is_continue = any(
                    tok in rid or tok in rtitle
                    for tok in ("continue", "ondeck", "on deck", "inprogress", "in progress")
                )
                is_recent = any(
                    tok in rid or tok in rtitle
                    for tok in ("recent", "added", "latest", "new")
                )
                for it in adapted:
                    itype = str(it.get("type") or "").lower()
                    has_resume = (_safe_float(it.get("resume_pos")) or 0.0) > 0
                    if is_continue or has_resume:
                        if itype == "movie":
                            buckets["continue_watching_movies"].append(it)
                        elif itype in {"episode", "series"}:
                            buckets["continue_watching_tv"].append(it)
                    if is_recent or not is_continue:
                        if itype == "movie":
                            buckets["recently_added_movies"].append(it)
                        elif itype in {"series", "episode"}:
                            buckets["recently_added_tv"].append(it)
            return buckets

        if stype in {"jellyfin", "emby"}:
            fields = (
                "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,"
                "RunTimeTicks,UserData,SeriesName,SeriesId,ParentIndexNumber,IndexNumber,ProviderIds"
            )
            q_fields = _urlparse.quote(fields)

            def _fetch_buckets(base: str, token: str, uid: str):
                res_rows = []
                if uid:
                    res_url = (
                        f"{base}/Users/{_urlparse.quote(uid)}/Items/Resume"
                        f"?Limit={limit}&Fields={q_fields}"
                    )
                    try:
                        res_rows = jellyfin_receiver._extract_items(
                            _custom_jf_get_json(res_url, token=token, timeout=4.0)
                        )
                    except _urlerror.HTTPError as exc:
                        # Resume is optional. Let the server-level retry handle expired auth.
                        if exc.code == 401:
                            raise
                        exc.close()
                mov_url = (
                    f"{base}/Items?IncludeItemTypes=Movie&Recursive=true"
                    f"&SortBy=DateCreated&SortOrder=Descending&Limit={limit}&Fields={q_fields}"
                )
                tv_url = (
                    f"{base}/Items?IncludeItemTypes=Series,Episode&Recursive=true"
                    f"&SortBy=DateCreated&SortOrder=Descending&Limit={limit}&Fields={q_fields}"
                )
                mov_rows = jellyfin_receiver._extract_items(
                    _custom_jf_get_json(mov_url, token=token, timeout=4.0)
                )
                tv_rows = jellyfin_receiver._extract_items(
                    _custom_jf_get_json(tv_url, token=token, timeout=4.0)
                )
                return res_rows, mov_rows, tv_rows

            fetched, base, token, _uid = _call_custom_jf_with_reauth(server, _fetch_buckets)
            if not base or fetched is None:
                return None
            raw_res, raw_mov, raw_tv = fetched
            dt = (time.perf_counter() - t0) * 1000.0
            _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))

            for raw in raw_res:
                norm = jellyfin_receiver._normalize_catalog_item(raw, base=base, token=token)
                tagged = _tag_item_source(norm, server, latency_ms=dt)
                if str(tagged.get("type") or "").lower() == "movie":
                    buckets["continue_watching_movies"].append(tagged)
                else:
                    buckets["continue_watching_tv"].append(tagged)
            for raw in raw_mov:
                norm = jellyfin_receiver._normalize_catalog_item(raw, base=base, token=token)
                buckets["recently_added_movies"].append(
                    _tag_item_source(norm, server, latency_ms=dt)
                )
            for raw in raw_tv:
                norm = jellyfin_receiver._normalize_catalog_item(raw, base=base, token=token)
                buckets["recently_added_tv"].append(
                    _tag_item_source(norm, server, latency_ms=dt)
                )
            return buckets
    except Exception as exc:
        _record_latency(sid, None, connected=False, error=str(exc))
        logger.warning("browse_home_server_failed server=%s err=%s", sid, _safe_error(exc))
    return None


def _custom_plex_client(server: dict[str, Any]) -> PlexClient:
    base = str(server.get("server_url") or "").strip().rstrip("/")
    token = str(server.get("token") or server.get("api_key") or "").strip()
    return PlexClient(base, token=token, identity=plex_auth.auth_manager.identity)


def _custom_plex_track_options(
    part: dict[str, Any], *, stream_type: int
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    streams = part.get("Stream") if isinstance(part.get("Stream"), list) else []
    for stream in streams:
        if not isinstance(stream, dict) or _safe_int(stream.get("streamType")) != stream_type:
            continue
        stream_id = str(stream.get("id") or "").strip()
        if not re.fullmatch(r"\d+", stream_id):
            continue
        language = str(stream.get("language") or stream.get("languageCode") or "").strip()
        codec = str(stream.get("codec") or "").strip()
        label = str(
            stream.get("extendedDisplayTitle")
            or stream.get("displayTitle")
            or stream.get("title")
            or language
            or codec.upper()
            or ("Audio track" if stream_type == 2 else "Subtitle track")
        ).strip()
        out.append(
            {
                "id": stream_id,
                "label": label,
                "language": language,
                "language_code": str(stream.get("languageCode") or "").strip(),
                "codec": codec,
                "channels": _safe_int(stream.get("channels")) or None,
                "default": _safe_int(stream.get("default")) == 1,
                "forced": _safe_int(stream.get("forced")) == 1,
            }
        )
    return out


def _custom_plex_versions(server_id: str, raw: dict[str, Any]) -> list[dict[str, Any]]:
    versions: list[dict[str, Any]] = []
    media_values = raw.get("Media") if isinstance(raw.get("Media"), list) else []
    for media in media_values:
        if not isinstance(media, dict):
            continue
        media_id = str(media.get("id") or "").strip()
        parts = media.get("Part") if isinstance(media.get("Part"), list) else []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("accessible") is False or part.get("exists") is False:
                continue
            part_path = plex_service._safe_upstream_path(part.get("key"))
            if not part_path or not part_path.startswith("/library/parts/"):
                continue
            resolution = str(media.get("videoResolution") or "").strip().upper()
            container = str(media.get("container") or part.get("container") or "").strip()
            video_codec = str(media.get("videoCodec") or "").strip()
            audio_codec = str(media.get("audioCodec") or "").strip()
            label_parts = [v for v in (resolution, container.upper()) if v]
            if video_codec:
                label_parts.append(video_codec.upper())
            versions.append(
                {
                    "id": encode_item_id(server_id, part_path),
                    **({"media_id": media_id} if media_id else {}),
                    **({"part_id": str(part.get("id"))} if part.get("id") is not None else {}),
                    "label": " · ".join(label_parts) or f"Version {len(versions) + 1}",
                    "container": container,
                    "video_codec": video_codec,
                    "audio_codec": audio_codec,
                    "width": _safe_int(media.get("width")) or None,
                    "height": _safe_int(media.get("height")) or None,
                    "size": _safe_int(part.get("size")) or None,
                    "audio_tracks": _custom_plex_track_options(part, stream_type=2),
                    "subtitle_tracks": _custom_plex_track_options(part, stream_type=3),
                }
            )
    return versions


def _custom_plex_raw_to_dict(
    server: dict[str, Any],
    raw: dict[str, Any],
    *,
    detail: bool = False,
) -> dict[str, Any] | None:
    sid = str(server.get("id") or "")
    mtype = str(raw.get("type") or "").strip().lower()
    key = str(raw.get("key") or "").strip()
    if mtype not in {"movie", "show", "season", "episode"} or not key.startswith("/"):
        return None
    if mtype in {"show", "season"}:
        key = key.removesuffix("/children")
    duration = int(raw.get("duration") or 0)
    offset = int(raw.get("viewOffset") or 0)
    progress = round(min(100.0, (offset / duration) * 100.0), 1) if duration > 0 else 0.0
    thumb_path = str(raw.get("thumb") or "").strip()
    art_path = str(raw.get("art") or "").strip()
    poster_url = (
        f"/browse/artwork/{_urlparse.quote(sid)}?path={_urlparse.quote(thumb_path)}"
        if thumb_path.startswith("/")
        else ""
    )
    backdrop_url = (
        f"/browse/artwork/{_urlparse.quote(sid)}?path={_urlparse.quote(art_path)}"
        if art_path.startswith("/")
        else ""
    )
    subtitle_parts: list[str] = []
    if mtype == "episode":
        if raw.get("grandparentTitle"):
            subtitle_parts.append(str(raw["grandparentTitle"]))
        s_idx = _safe_int(raw.get("parentIndex"))
        e_idx = _safe_int(raw.get("index"))
        if s_idx is not None and e_idx is not None:
            subtitle_parts.append(f"S{s_idx:02d} E{e_idx:02d}")
    elif raw.get("year"):
        subtitle_parts.append(str(raw.get("year")))

    sort_title = str(raw.get("titleSort") or "").strip()
    out: dict[str, Any] = {
        "id": key,
        "type": mtype,
        "title": str(raw.get("title") or "Untitled"),
        "subtitle": " · ".join(subtitle_parts),
        "series_id": str(raw.get("grandparentKey") or "") if mtype == "episode" else "",
        "year": _safe_int(raw.get("year")),
        "duration_ms": duration or None,
        "view_offset_ms": offset,
        "progress": progress,
        "watched": int(raw.get("viewCount") or 0) > 0,
        "index": _safe_int(raw.get("index")),
        "parent_index": _safe_int(raw.get("parentIndex")),
        "poster_url": poster_url,
        "backdrop_url": backdrop_url,
        "summary": str(raw.get("summary") or ""),
        **({"_sort_title": sort_title} if sort_title else {}),
    }
    if detail:
        out["overview"] = str(raw.get("summary") or "")
        out["versions"] = _custom_plex_versions(sid, raw)
    return out


def _custom_plex_home(
    server: dict[str, Any], *, limit: int = 24
) -> tuple[list[dict[str, Any]], float]:
    t0 = time.perf_counter()
    client = _custom_plex_client(server)
    payload = client.get(
        "/hubs",
        query={"includeGuids": 1, "includeCollections": 0, "includeExternalMedia": 0},
    )
    dt = (time.perf_counter() - t0) * 1000.0
    container = payload.get("MediaContainer") if isinstance(payload, dict) else {}
    hubs = container.get("Hub") if isinstance(container, dict) else []
    rows: list[dict[str, Any]] = []
    for hub in hubs if isinstance(hubs, list) else []:
        if not isinstance(hub, dict):
            continue
        records = hub.get("Metadata") if isinstance(hub.get("Metadata"), list) else []
        items = [
            it
            for r in records
            if isinstance(r, dict) and (it := _custom_plex_raw_to_dict(server, r)) is not None
        ][:limit]
        if items:
            rows.append(
                {
                    "id": str(hub.get("hubIdentifier") or hub.get("key") or ""),
                    "title": str(hub.get("title") or "Plex"),
                    "items": items,
                }
            )
    return rows, dt


def get_unified_home(*, limit: int = 24, refresh: bool = False) -> dict[str, Any]:
    lim = max(1, min(60, int(limit)))
    servers = _active_servers()
    merged: dict[str, list[dict[str, Any]]] = {
        "continue_watching_movies": [],
        "continue_watching_tv": [],
        "recently_added_movies": [],
        "recently_added_tv": [],
    }
    def fetch(server):
        return server["id"], _fetch_server_home_buckets(server, limit=lim, refresh=refresh)

    responsive = set()
    for sid, res in _fan_out(
        [(s["id"], partial(fetch, s)) for s in servers], operation="home"
    ):
        if res is None:
            continue
        responsive.add(sid)
        for key in merged:
            merged[key].extend(res.get(key) or [])

    # Never spend a second or third timeout on a server that missed home.
    for kind, key in (("movie", "recently_added_movies"), ("series", "recently_added_tv")):
        if responsive and not merged[key]:
            try:
                page = _list_unified_catalog(
                    kind=kind, sort="added", limit=lim, start=0, starts_with="",
                    refresh=refresh, server_ids=responsive,
                )
                merged[key] = page["items"]
            except Exception:
                pass

    row_defs = [
        ("recently_added_movies", "Recently Added Movies"),
        ("recently_added_tv", "Recently Added TV"),
        ("continue_watching_movies", "Continue Watching Movies"),
        ("continue_watching_tv", "Continue Watching TV"),
    ]
    rows: list[dict[str, Any]] = []
    for row_id, row_title in row_defs:
        deduped = deduplicate_items(merged[row_id])[:lim]
        if row_id.startswith("continue_watching") and not deduped:
            continue
        rows.append({"id": row_id, "title": row_title, "items": deduped})

    st = status_summary()
    return {
        "ok": True,
        "rows": rows,
        "generated_ts": int(time.time()),
        "connected": st["connected"],
        "active_server_count": st["active_server_count"],
        "best_latency_ms": st["best_latency_ms"],
        "servers": st["servers"],
    }


MAX_PLEX_STARTS_WITH_SCAN = 2000


def _clean_plex_sort_title(item: dict[str, Any]) -> str:
    explicit = str(item.get("_sort_title") or item.get("sort_title") or "").strip()
    if explicit:
        return explicit.lstrip("\"'“”‘’([ ")
    raw = str(item.get("title") or "").strip().lstrip("\"'“”‘’([ ")
    return re.sub(r"^(?:the|an|a)\s+", "", raw, flags=re.IGNORECASE).strip() or raw


def _plex_item_matches_starts_with(item: dict[str, Any], letter: str) -> bool:
    wanted = str(letter or "").strip()[:1].upper()
    if not wanted:
        return True
    sort_head = _clean_plex_sort_title(item)[:1].upper()
    raw_head = str(item.get("title") or "").strip()[:1].upper()
    if wanted == "#":
        return bool(sort_head and not sort_head.isalpha())
    return sort_head == wanted or raw_head == wanted


def _plex_sort_for_unified(sort_key: str) -> str:
    s = str(sort_key or "").strip().lower()
    if s == "added":
        return "added"
    if s == "title_desc":
        return "title_desc"
    if s == "year_asc":
        return "year_asc"
    if s == "year_desc":
        return "year"
    return "title"


@dataclass
class _CatalogPrefix:
    expires: float
    items: list[dict] = field(default_factory=list)
    total: int = 0
    offset: int | None = 0


_PREFIX_LOCK = threading.Lock()
_PREFIXES: dict[tuple, _CatalogPrefix] = {}
_PREFIX_TTL_SEC = 12.0
_MAX_PREFIX_ROWS = 12_000


def _catalog_prefix(
    key: tuple, *, restart: bool, target: int, page_size: int, ttl: float, fetch: Callable,
) -> _CatalogPrefix:
    """Extend a single source/library cursor. Never hold the lock across I/O."""
    now = time.monotonic()
    with _PREFIX_LOCK:
        for old in list(_PREFIXES):
            if _PREFIXES[old].expires <= now:
                del _PREFIXES[old]
        if restart or key not in _PREFIXES:
            _PREFIXES[key] = _CatalogPrefix(now + ttl)
        base = _PREFIXES[key]
        while len(_PREFIXES) > 32:
            del _PREFIXES[next(iter(_PREFIXES))]
    if base.offset is None or base.offset >= target:
        return base
    result = _CatalogPrefix(base.expires, list(base.items), base.total, base.offset)
    while result.offset is not None and result.offset < target:
        offset = result.offset
        try:
            rows, total, cursor = fetch(offset, min(page_size, target - offset))
        except (_urlerror.HTTPError, PlexError) as exc:
            status = exc.code if isinstance(exc, _urlerror.HTTPError) else (
                exc.upstream_status or exc.status_code
            )
            if status in (401, 403):
                with _PREFIX_LOCK:
                    if base is _PREFIXES.get(key):
                        del _PREFIXES[key]
            raise
        result.items.extend(rows)
        result.total = total
        result.offset = int(cursor) if cursor is not None and int(cursor) > offset else None

    with _PREFIX_LOCK:
        # A concurrent refresh/clear or eviction retires this writer.
        if _PREFIXES.get(key) is base:
            _PREFIXES.pop(key)
            if ttl > 0 and len(result.items) <= _MAX_PREFIX_ROWS and result.items:
                _PREFIXES[key] = result
                while sum(len(v.items) for v in _PREFIXES.values()) > _MAX_PREFIX_ROWS:
                    del _PREFIXES[next(iter(_PREFIXES))]
    return result


def _fetch_server_catalog_items(
    server: dict[str, Any],
    *,
    kind: str,  # "movie" | "series"
    sort: str,
    limit: int,
    start: int,
    starts_with: str,
    refresh: bool,
) -> tuple[list[dict[str, Any]], int]:
    sid = str(server.get("id") or "")
    stype = str(server.get("type") or "jellyfin").lower()
    t0 = time.perf_counter()
    fetch_count = max(limit + start + 1, 120)

    def prefix(scope, fetch, page_size=5000, ttl=_PREFIX_TTL_SEC):
        # Keys never contain literal credentials. User, generation and library
        # all matter, even when the visible server name and URL are unchanged.
        identity = hashlib.sha256(repr((server.get("server_url"), scope)).encode()).digest()
        return _catalog_prefix(
            (sid, kind, sort, starts_with, identity), restart=refresh or start == 0,
            target=fetch_count, page_size=page_size, fetch=fetch, ttl=ttl,
        )

    try:
        if sid == "jf_primary":
            fetch_page = (
                jellyfin_receiver.list_movies if kind == "movie" else jellyfin_receiver.list_series
            )

            def catalog_identity():
                return jellyfin_receiver.catalog_epoch(), jellyfin_receiver._catalog_request_inputs()

            scope = catalog_identity()
            fetched = False

            def _primary_page(offset, size):
                nonlocal fetched
                fetched = True
                payload = fetch_page(
                    sort=sort, limit=size, start_index=offset, starts_with=starts_with, refresh=refresh,
                )
                if scope != catalog_identity():
                    raise ValueError("Jellyfin catalog profile changed")
                page = payload.get("items") or []
                end = offset + len(page)
                total = int(payload.get("count") or end)
                return page, total, end if page and end < total else None

            ttl = min(_PREFIX_TTL_SEC, jellyfin_receiver._catalog_ttl_sec("search"))
            cached = prefix(scope, _primary_page, ttl=ttl)
            raw_items, total = cached.items, cached.total
            if fetched:
                dt = (time.perf_counter() - t0) * 1000.0
                _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
            else:
                dt = get_server_metrics(sid).get("latency_ms")
            tagged = [
                _tag_item_source(it, server, latency_ms=dt)
                for it in (raw_items if isinstance(raw_items, list) else [])
                if isinstance(it, dict)
            ]
            return tagged, total

        if sid == "plex_primary":
            if starts_with:
                fetch_count = max(fetch_count, MAX_PLEX_STARTS_WITH_SCAN)
            libs_payload = plex_service.catalog_service.libraries()
            libs = libs_payload.get("libraries") if isinstance(libs_payload, dict) else []
            wanted_section_type = "movie" if kind == "movie" else "show"
            plex_sort = _plex_sort_for_unified(sort)
            letter = starts_with[:1].upper() if starts_with else ""
            items_out: list[dict[str, Any]] = []
            total_count = 0
            catalog = plex_service.catalog_service
            session = catalog.auth_manager.selected_server_session()
            for lib in libs if isinstance(libs, list) else []:
                if not isinstance(lib, dict):
                    continue
                if str(lib.get("type") or "").lower() != wanted_section_type:
                    continue
                lib_id = str(lib.get("id") or "").strip()
                if not lib_id:
                    continue

                def _library_page(offset, size):
                    sec_res = catalog.library_items(lib_id, start=offset, limit=size, sort=plex_sort)
                    sec_items = [
                        pit for pit in (sec_res.get("items") or []) if isinstance(pit, dict)
                    ]
                    next_offset = sec_res.get("next_start")
                    if (
                        letter
                        and letter.isalpha()
                        and plex_sort == "title"
                        and sec_items
                        and all(
                            (_clean_plex_sort_title(pit)[:1].upper() > letter)
                            and (str(pit.get("title") or "").strip()[:1].upper() > letter)
                            for pit in sec_items
                            if _clean_plex_sort_title(pit)[:1].isalpha()
                        )
                        and any(_clean_plex_sort_title(pit)[:1].isalpha() for pit in sec_items)
                    ):
                        next_offset = None
                    return sec_items, int(sec_res.get("count") or len(sec_items)), next_offset

                # Section references may be minted anew on each request.
                path = catalog._resolve(session, lib_id, expected_kind="section")["path"]
                scope = (
                    session.account_id, session.machine_id, session.generation,
                    session.reference_key, path, lib.get("updated_at"),
                )
                cached = prefix(scope, _library_page, 100)
                items_out.extend(cached.items)
                total_count += cached.total
            catalog.auth_manager.assert_server_session_current(session)
            dt = (time.perf_counter() - t0) * 1000.0
            _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
            adapted = [_adapt_plex_item(it, server, latency_ms=dt) for it in items_out]
            if starts_with:
                adapted = [
                    it for it in adapted if _plex_item_matches_starts_with(it, starts_with)
                ]
            adapted = [
                {k: v for k, v in it.items() if k != "_sort_title"} for it in adapted
            ]
            return adapted, len(adapted) if starts_with else max(total_count, len(adapted))

        if stype in {"jellyfin", "emby"}:
            sort_map: dict[str, tuple[str, str]] = {
                "added": ("DateCreated", "Descending"),
                "title_asc": ("SortName", "Ascending"),
                "title_desc": ("SortName", "Descending"),
                "year_desc": ("ProductionYear,SortName", "Descending"),
                "year_asc": ("ProductionYear,SortName", "Ascending"),
            }
            sort_by, sort_order = sort_map.get(sort, sort_map["title_asc"])
            fields = (
                "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,"
                "RunTimeTicks,UserData,SeriesName,SeriesId,ParentIndexNumber,IndexNumber,ProviderIds"
            )

            fetched = False

            def _fetch_catalog_pages(base: str, token: str, uid: str):
                def _custom_page(offset, size):
                    nonlocal fetched
                    fetched = True
                    params: dict[str, str] = {
                        "IncludeItemTypes": "Movie" if kind == "movie" else "Series",
                        "Recursive": "true",
                        "SortBy": sort_by,
                        "SortOrder": sort_order,
                        "StartIndex": str(offset),
                        "Limit": str(size),
                        "Fields": fields,
                    }
                    if starts_with:
                        params["NameStartsWithOrGreater"] = starts_with[0].upper()
                    q = _urlparse.urlencode(params)
                    url = (
                        f"{base}/Users/{_urlparse.quote(uid, safe='')}/Items?{q}"
                        if uid
                        else f"{base}/Items?{q}"
                    )
                    payload = _custom_jf_get_json(url, token=token, timeout=5.0)
                    page_rows = jellyfin_receiver._extract_items(payload)
                    end = offset + len(page_rows)
                    total = jellyfin_receiver._extract_total_count(payload, end)
                    normalized = [
                        jellyfin_receiver._normalize_catalog_item(r, base=base, token=token)
                        for r in page_rows
                    ]
                    return normalized, total, end if page_rows and end < total else None

                cached = prefix((base, token, uid, server.get("username")), _custom_page)
                return cached.items, cached.total

            res_pages, base, token, _uid = _call_custom_jf_with_reauth(
                server, _fetch_catalog_pages
            )
            if not base or res_pages is None:
                return [], 0
            rows, total = res_pages
            if fetched:
                dt = (time.perf_counter() - t0) * 1000.0
                _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
            else:
                dt = get_server_metrics(sid).get("latency_ms")
            items = [_tag_item_source(r, server, latency_ms=dt) for r in rows]
            return items, total

        if stype == "plex":
            if starts_with:
                fetch_count = max(fetch_count, MAX_PLEX_STARTS_WITH_SCAN)
            client = _custom_plex_client(server)
            sec_payload = client.get("/library/sections")
            container = (
                sec_payload.get("MediaContainer") if isinstance(sec_payload, dict) else {}
            )
            dirs = container.get("Directory") if isinstance(container, dict) else []
            wanted_type = "movie" if kind == "movie" else "show"
            plex_sort = plex_service.SORTS.get(_plex_sort_for_unified(sort), "titleSort:asc")
            letter = starts_with[:1].upper() if starts_with else ""
            raw_list: list[dict[str, Any]] = []
            total_count = 0
            for d in dirs if isinstance(dirs, list) else []:
                if not isinstance(d, dict):
                    continue
                if str(d.get("type") or "").lower() != wanted_type:
                    continue
                skey = str(d.get("key") or "").strip()
                if not skey:
                    continue

                def _section_page(offset, size):
                    sec_query: dict[str, object] = {
                        "sort": plex_sort,
                        "includeGuids": 1,
                        "X-Plex-Container-Start": offset,
                        "X-Plex-Container-Size": size,
                    }
                    if letter and letter.isalpha():
                        sec_query["firstCharacter"] = letter
                    p = client.get(
                        f"/library/sections/{_urlparse.quote(skey, safe='')}/all",
                        query=sec_query,
                    )
                    c = p.get("MediaContainer") or {}
                    recs = c.get("Metadata") or []
                    section_total = int(c.get("totalSize") or len(recs))
                    page_converted: list[dict[str, Any]] = []
                    for r in recs:
                        if isinstance(r, dict):
                            conv = _custom_plex_raw_to_dict(server, r)
                            if conv:
                                page_converted.append(conv)
                    end = offset + len(recs)
                    if (
                        letter
                        and letter.isalpha()
                        and plex_sort == "titleSort:asc"
                        and page_converted
                        and all(
                            (_clean_plex_sort_title(conv)[:1].upper() > letter)
                            and (str(conv.get("title") or "").strip()[:1].upper() > letter)
                            for conv in page_converted
                            if _clean_plex_sort_title(conv)[:1].isalpha()
                        )
                        and any(_clean_plex_sort_title(conv)[:1].isalpha() for conv in page_converted)
                    ):
                        end = section_total
                    return page_converted, section_total, end if recs and end < section_total else None

                cached = prefix((server.get("token"), server.get("api_key"), skey, d.get("updatedAt")),
                                _section_page, 100)
                raw_list.extend(cached.items)
                total_count += cached.total
            dt = (time.perf_counter() - t0) * 1000.0
            _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
            adapted = [_adapt_plex_item(it, server, latency_ms=dt) for it in raw_list]
            if starts_with:
                adapted = [
                    it for it in adapted if _plex_item_matches_starts_with(it, starts_with)
                ]
            adapted = [
                {k: v for k, v in it.items() if k != "_sort_title"} for it in adapted
            ]
            return adapted, len(adapted) if starts_with else max(total_count, len(adapted))
    except Exception as exc:
        _record_latency(sid, None, connected=False, error=str(exc))
        logger.warning("browse_catalog_failed server=%s kind=%s err=%s", sid, kind, _safe_error(exc))
    return [], 0


def _sort_unified_items(items: list[dict[str, Any]], sort_key: str) -> list[dict[str, Any]]:
    s = str(sort_key or "title_asc").strip().lower()
    if s == "title_asc":
        return sorted(items, key=lambda x: str(x.get("title") or "").lower())
    if s == "title_desc":
        return sorted(items, key=lambda x: str(x.get("title") or "").lower(), reverse=True)
    if s == "year_desc":
        return sorted(
            items,
            key=lambda x: (
                _safe_int(_extract_year(x.get("year"))) or 0,
                str(x.get("title") or "").lower(),
            ),
            reverse=True,
        )
    if s == "year_asc":
        return sorted(
            items,
            key=lambda x: (
                _safe_int(_extract_year(x.get("year"))) or 9999,
                str(x.get("title") or "").lower(),
            ),
        )
    # For "added", preserve the interleaved recency order from servers
    return items


def list_unified_movies(
    *,
    sort: str = "added",
    limit: int = 60,
    start: int = 0,
    starts_with: str = "",
    refresh: bool = False,
) -> dict[str, Any]:
    return _list_unified_catalog(
        kind="movie",
        sort=sort,
        limit=limit,
        start=start,
        starts_with=starts_with,
        refresh=refresh,
    )


def list_unified_series(
    *,
    sort: str = "title_asc",
    limit: int = 60,
    start: int = 0,
    starts_with: str = "",
    refresh: bool = False,
) -> dict[str, Any]:
    return _list_unified_catalog(
        kind="series",
        sort=sort,
        limit=limit,
        start=start,
        starts_with=starts_with,
        refresh=refresh,
    )


def _list_unified_catalog(
    *,
    kind: str,
    sort: str,
    limit: int,
    start: int,
    starts_with: str,
    refresh: bool,
    server_ids: set[str] | None = None,
) -> dict[str, Any]:
    lim = max(1, min(5000, int(limit)))
    start_idx = max(0, int(start))
    sort_key = str(sort or ("added" if kind == "movie" else "title_asc")).strip().lower()
    letter = str(starts_with or "").strip()[:1].upper()
    servers = sorted(_active_servers(), key=lambda server: str(server.get("id") or ""))
    if server_ids is not None:
        servers = [s for s in servers if s["id"] in server_ids]
    per_server_items: list[list[dict[str, Any]]] = []
    unseen_count = 0

    # Results keep server order across pages, regardless of response timing.
    for items, count in _fan_out(
        [
            (
                str(s.get("id") or ""),
                partial(
                    _fetch_server_catalog_items,
                    s,
                    kind=kind,
                    sort=sort_key,
                    limit=lim,
                    start=start_idx,
                    starts_with=letter,
                    refresh=refresh,
                ),
            )
            for s in servers
        ],
        operation="catalog",
    ):
        unseen_count += max(0, count - len(items))
        if items:
            per_server_items.append(items)

    # Interleave items round-robin across servers before deduplicating so "added" sort stays fair
    combined: list[dict[str, Any]] = []
    max_len = max((len(lst) for lst in per_server_items), default=0)
    for i in range(max_len):
        for lst in per_server_items:
            if i < len(lst):
                combined.append(lst[i])

    deduped = deduplicate_items(combined)
    sorted_items = _sort_unified_items(deduped, sort_key)
    # Until every source is exhausted, count is an upper bound: unseen
    # records may still duplicate another server's copy. Keep paging enabled.
    total = len(sorted_items) + unseen_count
    sliced = copy.deepcopy(sorted_items[start_idx : start_idx + lim])
    next_start = (start_idx + len(sliced)) if (start_idx + len(sliced)) < total else None
    st = status_summary()
    return {
        "ok": True,
        "sort": sort_key,
        "items": sliced,
        "count": total,
        "start_index": start_idx,
        "limit": lim,
        "next_start_index": next_start,
        "starts_with": letter,
        "connected": bool(st.get("connected")),
        "active_server_count": int(st.get("active_server_count") or 0),
        "best_latency_ms": st.get("best_latency_ms"),
        "servers": st.get("servers") or [],
    }


def _find_server_by_id(
    server_id: str, *, include_disabled: bool = False
) -> dict[str, Any] | None:
    sid = str(server_id or "jf_primary").strip()
    for s in _collect_configured_servers(include_disabled=include_disabled):
        if str(s.get("id") or "") == sid:
            return s
    return None


def _series_member_sources(series_id: str) -> list[tuple[dict[str, Any], str]]:
    """Return all (server, raw_series_id) pairs for a potentially deduplicated series."""
    with _SERIES_GROUP_LOCK:
        grouped = list(_SERIES_GROUPS.get(series_id) or [])
    out: list[tuple[dict[str, Any], str]] = []
    seen: set[tuple[str, str]] = set()
    if grouped:
        for sid, rid, _title, _year in grouped:
            srv = _find_server_by_id(sid)
            if srv and (sid, rid) not in seen:
                seen.add((sid, rid))
                out.append((srv, rid))
    sid, rid = decode_item_id(series_id)
    srv = _find_server_by_id(sid)
    if srv and (sid, rid) not in seen:
        out.insert(0, (srv, rid))
    return out


def list_unified_series_seasons(series_id: str, *, refresh: bool = False) -> dict[str, Any]:
    members = _series_member_seasons(series_id, refresh=refresh)
    by_num: dict[int, dict[str, Any]] = {}
    for season in members:
        num = _safe_int(season.get("season_number"))
        if num is None:
            continue
        existing = by_num.get(num)
        if existing is None:
            by_num[num] = season
        else:
            # Prefer lowest latency
            cur_lat = _safe_float(existing.get("source_latency_ms")) or 999999.0
            new_lat = _safe_float(season.get("source_latency_ms")) or 999999.0
            if new_lat < cur_lat:
                by_num[num] = season
    seasons = [by_num[k] for k in sorted(by_num.keys())]
    st = status_summary()
    return {
        "ok": True,
        "series_id": series_id,
        "seasons": seasons,
        "count": len(seasons),
        "connected": st["connected"],
    }


def _all_primary_plex_children(item_id: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    start = 0
    while True:
        page = plex_service.catalog_service.children(item_id, start=start, limit=100)
        items.extend(item for item in (page.get("items") or []) if isinstance(item, dict))
        next_start = _safe_int(page.get("next_start"))
        if next_start is None or next_start <= start:
            return items
        start = next_start


def _all_custom_plex_children(client: PlexClient, raw_path: str) -> list[dict[str, Any]]:
    safe_path = plex_service._safe_upstream_path(raw_path)
    if not safe_path or not safe_path.startswith("/library/metadata/"):
        return []
    base_path = safe_path.removesuffix("/children").rstrip("/")
    children_path = f"{base_path}/children"
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        query = (
            {"X-Plex-Container-Start": offset, "X-Plex-Container-Size": 100}
            if offset > 0
            else None
        )
        p = client.get(children_path, query=query) if query else client.get(children_path)
        c = p.get("MediaContainer") if isinstance(p, dict) else {}
        recs = (c.get("Metadata") or []) if isinstance(c, dict) else []
        for r in recs:
            if isinstance(r, dict):
                items.append(r)
        total = _safe_int(c.get("totalSize") if isinstance(c, dict) else None)
        offset += len(recs)
        if not recs or total is None or offset >= total:
            return items


def _series_member_seasons(
    series_id: str, *, refresh: bool = False
) -> list[dict[str, Any]]:
    members = _series_member_sources(series_id)

    def _member_seasons(server: dict[str, Any], raw_sid: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        sid = str(server.get("id") or "")
        stype = str(server.get("type") or "jellyfin").lower()
        lat = get_server_metrics(sid).get("latency_ms")
        try:
            if sid == "jf_primary":
                res = jellyfin_receiver.list_series_seasons(raw_sid, refresh=refresh)
                for s in res.get("seasons") or []:
                    if isinstance(s, dict):
                        sc = dict(s)
                        sc["series_id"] = series_id
                        sc["source_id"] = sid
                        sc["source_latency_ms"] = lat
                        out.append(sc)
            elif sid == "plex_primary":
                for s in _all_primary_plex_children(raw_sid):
                    if isinstance(s, dict) and str(s.get("type") or "").lower() == "season":
                        num = _safe_int(s.get("index"))
                        if num is None:
                            continue
                        out.append(
                            {
                                "series_id": series_id,
                                "season_id": encode_item_id(sid, str(s.get("id") or "")),
                                "season_number": num,
                                "title": str(s.get("title") or f"Season {num}"),
                                "subtitle": str(s.get("title") or f"Season {num}"),
                                "thumbnail": str(s.get("poster_url") or ""),
                                "source_id": sid,
                                "source_latency_ms": lat,
                            }
                        )
            elif stype in {"jellyfin", "emby"}:
                base, token, uid = _resolve_custom_jf_auth(server)
                if not base:
                    return out
                seasons_raw = jellyfin_receiver._fetch_series_seasons(
                    base=base, series_id=raw_sid, user_id=uid, timeout=4.5, token=token,
                    generation=jellyfin_receiver.config_generation(),
                )
                for row in seasons_raw:
                    num = _safe_int(row.get("season_number"))
                    if num is None:
                        continue
                    s_id = str(row.get("season_id") or "")
                    thumb = f"{base}/Items/{_urlparse.quote(s_id or raw_sid, safe='')}/Images/Primary"
                    if token:
                        thumb = f"{thumb}?api_key={_urlparse.quote(token, safe='')}"
                    out.append(
                        attach_local_thumbnail(
                            {
                                "series_id": series_id,
                                "season_id": encode_item_id(sid, s_id) if s_id else "",
                                "season_number": num,
                                "title": f"Season {num}",
                                "subtitle": f"Season {num}",
                                "thumbnail": thumb,
                                "source_id": sid,
                                "source_latency_ms": lat,
                            }
                        )
                    )
            elif stype == "plex":
                client = _custom_plex_client(server)
                for r in _all_custom_plex_children(client, raw_sid):
                    num = _safe_int(r.get("index"))
                    if num is None:
                        continue
                    conv = _custom_plex_raw_to_dict(server, r)
                    out.append(
                        {
                            "series_id": series_id,
                            "season_id": encode_item_id(sid, str((conv or {}).get("id") or "")),
                            "season_number": num,
                            "title": str(r.get("title") or f"Season {num}"),
                            "subtitle": str(r.get("title") or f"Season {num}"),
                            "thumbnail": str((conv or {}).get("poster_url") or ""),
                            "source_id": sid,
                            "source_latency_ms": lat,
                        }
                    )
        except Exception as exc:
            logger.debug("browse_seasons_failed server=%s err=%s", sid, _safe_error(exc))
        return out

    results = _fan_out(
        [
            (str(server.get("id") or ""), partial(_member_seasons, server, raw_sid))
            for server, raw_sid in members
        ],
        operation="seasons",
    )
    return [season for seasons in results for season in seasons]


def list_unified_series_episodes(
    series_id: str,
    *,
    season_id: str = "",
    season_number: int | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    members = _series_member_sources(series_id)
    wanted_season = _safe_int(season_number)
    wanted_season_srv, wanted_season_raw = decode_item_id(season_id) if season_id else ("", "")

    def _member_episodes(server: dict[str, Any], raw_sid: str) -> list[dict[str, Any]]:
        all_episodes: list[dict[str, Any]] = []
        sid = str(server.get("id") or "")
        stype = str(server.get("type") or "jellyfin").lower()
        lat = get_server_metrics(sid).get("latency_ms")
        raw_seas = wanted_season_raw if (season_id and wanted_season_srv == sid) else ""
        try:
            if sid == "jf_primary":
                res = jellyfin_receiver.list_series_episodes(
                    raw_sid,
                    season_id=raw_seas,
                    season_number=wanted_season,
                    refresh=refresh,
                )
                for ep in res.get("episodes") or []:
                    if isinstance(ep, dict):
                        tagged = _tag_item_source(ep, server, latency_ms=lat)
                        tagged["series_id"] = series_id
                        all_episodes.append(tagged)
            elif sid == "plex_primary":
                seasons_list = _all_primary_plex_children(raw_sid)
                wanted_path = ""
                if wanted_season is None and raw_seas:
                    catalog = plex_service.catalog_service
                    session = catalog.auth_manager.selected_server_session()
                    wanted_path = catalog._resolve(session, raw_seas, expected_kind="item")["path"]
                for s in seasons_list:
                    if not isinstance(s, dict) or str(s.get("type") or "").lower() != "season":
                        continue
                    s_num = _safe_int(s.get("index"))
                    s_ref = str(s.get("id") or "")
                    if wanted_season is not None and s_num != wanted_season:
                        continue
                    if wanted_path:
                        path = catalog._resolve(session, s_ref, expected_kind="item")["path"]
                        if path != wanted_path:
                            continue
                    if not s_ref:
                        continue
                    for ep in _all_primary_plex_children(s_ref):
                        if isinstance(ep, dict) and str(ep.get("type") or "").lower() == "episode":
                            adapted = _adapt_plex_item(ep, server, latency_ms=lat)
                            adapted["series_id"] = series_id
                            adapted["_plex_title"] = ep.get("title")
                            adapted["_plex_subtitle"] = ep.get("subtitle")
                            if adapted.get("season_number") is None:
                                adapted["season_number"] = s_num
                            all_episodes.append(adapted)
            elif stype in {"jellyfin", "emby"}:
                fields = (
                    "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,"
                    "RunTimeTicks,UserData,SeriesName,SeriesId,ParentIndexNumber,IndexNumber,"
                    "MediaStreams,DefaultAudioStreamIndex,DefaultSubtitleStreamIndex"
                )

                def _fetch_episodes(base: str, token: str, uid: str):
                    if wanted_season is not None:
                        return jellyfin_receiver._fetch_series_episodes_for_season_number(
                            base=base,
                            series_id=raw_sid,
                            season_number=int(wanted_season),
                            user_id=uid,
                            fields=fields,
                            timeout=5.0,
                            token=token,
                            generation=jellyfin_receiver.config_generation(),
                        )
                    q_f = _urlparse.quote(fields)
                    u = (
                        f"{base}/Shows/{_urlparse.quote(raw_sid, safe='')}/Episodes"
                        f"?Limit=5000&Fields={q_f}"
                    )
                    if raw_seas:
                        u += f"&SeasonId={_urlparse.quote(raw_seas, safe='')}"
                    if uid:
                        u += f"&UserId={_urlparse.quote(uid, safe='')}"
                    return jellyfin_receiver._extract_items(
                        _custom_jf_get_json(u, token=token, timeout=5.0)
                    )

                rows, base, token, _uid = _call_custom_jf_with_reauth(server, _fetch_episodes)
                if not base or rows is None:
                    return all_episodes
                for r in rows:
                    norm = jellyfin_receiver._normalize_catalog_item(r, base=base, token=token)
                    tagged = _tag_item_source(norm, server, latency_ms=lat)
                    tagged["series_id"] = series_id
                    all_episodes.append(tagged)
            elif stype == "plex":
                client = _custom_plex_client(server)
                seasons_list = _all_custom_plex_children(client, raw_sid)
                for s in seasons_list:
                    if not isinstance(s, dict):
                        continue
                    s_num = _safe_int(s.get("index"))
                    if wanted_season is not None and s_num != wanted_season:
                        continue
                    s_key = plex_service._safe_upstream_path(s.get("key")).removesuffix("/children").rstrip("/")
                    if wanted_season is None and raw_seas and s_key != raw_seas.removesuffix("/children").rstrip("/"):
                        continue
                    if not s_key.startswith("/library/metadata/"):
                        continue
                    for r in _all_custom_plex_children(client, s_key):
                        conv = _custom_plex_raw_to_dict(server, r)
                        if conv:
                            adapted = _adapt_plex_item(conv, server, latency_ms=lat)
                            adapted["series_id"] = series_id
                            all_episodes.append(adapted)
        except Exception as exc:
            logger.debug("browse_episodes_failed server=%s err=%s", sid, _safe_error(exc))
        return all_episodes

    results = _fan_out(
        [
            (str(server.get("id") or ""), partial(_member_episodes, server, raw_sid))
            for server, raw_sid in members
        ],
        operation="episodes",
    )
    deduped = deduplicate_items([ep for episodes in results for ep in episodes])
    deduped.sort(
        key=lambda x: (
            _safe_int(x.get("season_number")) if _safe_int(x.get("season_number")) is not None else 10000,
            _safe_int(x.get("episode_number")) if _safe_int(x.get("episode_number")) is not None else 10000,
            str(x.get("title") or "").lower(),
        )
    )
    st = status_summary()
    return {
        "ok": True,
        "series_id": series_id,
        "season_id": season_id,
        "season_number": wanted_season,
        "episodes": deduped,
        "count": len(deduped),
        "connected": st["connected"],
    }


def search_unified_catalog(
    query: str, *, limit: int = 30, refresh: bool = False
) -> dict[str, Any]:
    q = str(query or "").strip()
    if not q:
        return {"ok": True, "query": "", "items": [], "count": 0, "connected": True}
    lim = max(1, min(100, int(limit)))
    servers = _active_servers()

    def _search_one(server: dict[str, Any]) -> list[dict[str, Any]]:
        sid = str(server.get("id") or "")
        stype = str(server.get("type") or "jellyfin").lower()
        t0 = time.perf_counter()
        try:
            if sid == "jf_primary":
                res = jellyfin_receiver.search_catalog(q, limit=lim, refresh=refresh)
                dt = (time.perf_counter() - t0) * 1000.0
                _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
                return [
                    _tag_item_source(it, server, latency_ms=dt)
                    for it in (res.get("items") or [])
                    if isinstance(it, dict)
                ]
            if sid == "plex_primary":
                res = plex_service.catalog_service.search(q, limit=lim)
                dt = (time.perf_counter() - t0) * 1000.0
                _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
                return [
                    _adapt_plex_item(it, server, latency_ms=dt)
                    for it in (res.get("items") or [])
                    if isinstance(it, dict) and str(it.get("type") or "").lower() != "season"
                ]
            if stype in {"jellyfin", "emby"}:
                params = _urlparse.urlencode(
                    {
                        "SearchTerm": q,
                        "Recursive": "true",
                        "Limit": str(lim),
                        "IncludeItemTypes": "Movie,Episode,Series",
                        "Fields": "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,RunTimeTicks,UserData,SeriesName,SeriesId,ParentIndexNumber,IndexNumber,ProviderIds",
                    }
                )

                def _search_jf(base: str, token: str, uid: str):
                    url = (
                        f"{base}/Users/{_urlparse.quote(uid)}/Items?{params}"
                        if uid
                        else f"{base}/Items?{params}"
                    )
                    return _custom_jf_get_json(url, token=token, timeout=5.0)

                payload, base, token, _uid = _call_custom_jf_with_reauth(server, _search_jf)
                if not base:
                    return []
                dt = (time.perf_counter() - t0) * 1000.0
                _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
                rows = jellyfin_receiver._extract_items(payload)
                return [
                    _tag_item_source(
                        jellyfin_receiver._normalize_catalog_item(r, base=base, token=token),
                        server,
                        latency_ms=dt,
                    )
                    for r in rows
                ]
            if stype == "plex":
                client = _custom_plex_client(server)
                payload = client.get(
                    "/hubs/search", query={"query": q, "limit": lim, "includeGuids": 1}
                )
                dt = (time.perf_counter() - t0) * 1000.0
                _record_latency(sid, dt, connected=True, server_name=str(server.get("name") or ""))
                c = payload.get("MediaContainer") if isinstance(payload, dict) else {}
                out: list[dict[str, Any]] = []
                for hub in (c.get("Hub") or []) if isinstance(c, dict) else []:
                    if not isinstance(hub, dict):
                        continue
                    for r in hub.get("Metadata") or []:
                        if isinstance(r, dict):
                            conv = _custom_plex_raw_to_dict(server, r)
                            if conv and str(conv.get("type") or "").lower() != "season":
                                out.append(_adapt_plex_item(conv, server, latency_ms=dt))
                return out
        except Exception as exc:
            _record_latency(sid, None, connected=False, error=str(exc))
            logger.debug("browse_search_failed server=%s err=%s", sid, _safe_error(exc))
        return []

    results_per_server = _fan_out(
        [(str(s.get("id") or ""), partial(_search_one, s)) for s in servers],
        operation="search",
    )

    combined: list[dict[str, Any]] = []
    max_len = max((len(lst) for lst in results_per_server), default=0)
    for i in range(max_len):
        for lst in results_per_server:
            if i < len(lst):
                combined.append(lst[i])

    deduped = deduplicate_items(combined)[:lim]
    st = status_summary()
    return {
        "ok": True,
        "query": q,
        "items": deduped,
        "count": len(deduped),
        "connected": bool(st.get("connected")),
        "active_server_count": int(st.get("active_server_count") or 0),
        "best_latency_ms": st.get("best_latency_ms"),
        "servers": st.get("servers") or [],
    }


def get_unified_item_detail(item_id: str, *, refresh: bool = False) -> dict[str, Any] | None:
    sid, raw_id = decode_item_id(item_id)
    server = _find_server_by_id(sid)
    if not server or not raw_id:
        return None
    stype = str(server.get("type") or "jellyfin").lower()
    lat = get_server_metrics(sid).get("latency_ms")
    tagged: dict[str, Any] | None = None

    if sid == "jf_primary":
        item = jellyfin_receiver.get_item_detail(raw_id, refresh=refresh)
        if not item:
            return None
        tagged = _tag_item_source(item, server, latency_ms=lat)
    elif sid == "plex_primary":
        res = plex_service.catalog_service.item_detail(raw_id)
        pitem = res.get("item") if isinstance(res, dict) else None
        if not isinstance(pitem, dict):
            return None
        # Plex encrypts a fresh reference for each response. Retain the requested
        # reference so detail, cached overlays, and later actions share an identity.
        pitem = {**pitem, "id": raw_id}
        tagged = _adapt_plex_item(pitem, server, latency_ms=lat)
    elif stype in {"jellyfin", "emby"}:
        quoted = _urlparse.quote(raw_id, safe="")
        fields = (
            "Overview,ImageTags,BackdropImageTags,ProductionYear,PremiereDate,RunTimeTicks,"
            "UserData,SeriesId,SeriesName,ParentIndexNumber,IndexNumber,MediaStreams,"
            "MediaSources,DefaultAudioStreamIndex,DefaultSubtitleStreamIndex,ProviderIds"
        )

        def _fetch_detail(base: str, token: str, uid: str):
            url = (
                f"{base}/Users/{_urlparse.quote(uid, safe='')}/Items/{quoted}?Fields={fields}"
                if uid
                else f"{base}/Items/{quoted}?Fields={fields}"
            )
            return _custom_jf_get_json(url, token=token, timeout=5.0)

        payload, base, token, _uid = _call_custom_jf_with_reauth(server, _fetch_detail)
        if not base or not isinstance(payload, dict) or not payload:
            return None
        norm = jellyfin_receiver._normalize_catalog_item(payload, base=base, token=token)
        tagged = _tag_item_source(norm, server, latency_ms=lat)
    elif stype == "plex":
        safe_path = plex_service._safe_upstream_path(raw_id)
        if not safe_path or not safe_path.startswith("/library/metadata/"):
            return None
        client = _custom_plex_client(server)
        payload = client.get(safe_path, query={"includeGuids": 1, "includeExtras": 0})
        c = payload.get("MediaContainer") if isinstance(payload, dict) else {}
        recs = (c.get("Metadata") or []) if isinstance(c, dict) else []
        if not recs or not isinstance(recs[0], dict):
            return None
        conv = _custom_plex_raw_to_dict(server, recs[0], detail=True)
        tagged = _adapt_plex_item(conv, server, latency_ms=lat) if conv else None

    if not tagged:
        return None
    tagged.pop("_sort_title", None)
    return _apply_deduped_item_overlay(tagged)


def get_unified_item_adjacent(item_id: str, *, refresh: bool = False) -> dict[str, Any]:
    sid, raw_id = decode_item_id(item_id)
    server = _find_server_by_id(sid)
    if not server or not raw_id:
        return {"prev": None, "next": None}
    lat = get_server_metrics(sid).get("latency_ms")
    if sid == "jf_primary":
        nav = jellyfin_receiver.get_adjacent_episodes(raw_id, refresh=refresh)
        prev = nav.get("prev") if isinstance(nav, dict) else None
        nxt = nav.get("next") if isinstance(nav, dict) else None
        if isinstance(prev, dict) or isinstance(nxt, dict):
            return {
                "prev": _tag_item_source(prev, server, latency_ms=lat) if isinstance(prev, dict) else None,
                "next": _tag_item_source(nxt, server, latency_ms=lat) if isinstance(nxt, dict) else None,
            }
    try:
        detail = get_unified_item_detail(item_id, refresh=refresh)
        if not isinstance(detail, dict) or str(detail.get("type") or "").lower() != "episode":
            return {"prev": None, "next": None}
        series_id = str(detail.get("series_id") or "").strip()
        if not series_id:
            return {"prev": None, "next": None}
        ep_res = list_unified_series_episodes(series_id, refresh=refresh)
        episodes = ep_res.get("episodes") if isinstance(ep_res, dict) else []
        if not isinstance(episodes, list) or not episodes:
            return {"prev": None, "next": None}
        cur_s = _safe_int(detail.get("season_number"))
        cur_e = _safe_int(detail.get("episode_number"))
        idx = next(
            (
                i
                for i, ep in enumerate(episodes)
                if isinstance(ep, dict)
                and (
                    str(ep.get("item_id") or "") == str(detail.get("item_id") or item_id)
                    or (
                        cur_s is not None
                        and cur_e is not None
                        and _safe_int(ep.get("season_number")) == cur_s
                        and _safe_int(ep.get("episode_number")) == cur_e
                    )
                )
            ),
            -1,
        )
        if idx < 0:
            return {"prev": None, "next": None}
        return {
            "prev": episodes[idx - 1] if idx > 0 else None,
            "next": episodes[idx + 1] if idx + 1 < len(episodes) else None,
        }
    except Exception:
        return {"prev": None, "next": None}


def perform_unified_action(
    item_id: str,
    command: str = "play_now",
    *,
    resume_pos: float | None = None,
    version_id: str = "",
    audio_id: str = "",
    subtitle_id: str = "",
) -> dict[str, Any]:
    sid, raw_id = decode_item_id(item_id)
    server = _find_server_by_id(sid)
    if not server or not raw_id:
        raise ValueError("Item or media server not found")
    stype = str(server.get("type") or "jellyfin").lower()
    cmd = str(command or "play_now").strip().lower()
    if cmd not in {"play_now", "play_next", "play_last", "resume"}:
        raise ValueError("unsupported command")

    canonical_id = encode_item_id(sid, raw_id)
    if cmd == "resume" and resume_pos is None:
        with _SERIES_GROUP_LOCK:
            overlay = _DEDUPED_ITEMS.get(canonical_id) or _DEDUPED_ITEMS.get(item_id)
        if isinstance(overlay, dict) and (_safe_float(overlay.get("resume_pos")) or 0.0) > 0:
            resume_pos = float(overlay["resume_pos"])

    if sid == "jf_primary":
        res = jellyfin_service.perform_item_action(
            raw_id,
            cmd,
            resume_pos=resume_pos,
            media_source_id=version_id,
            audio_stream_index=audio_id,
            subtitle_stream_index=subtitle_id,
        )
        if isinstance(res, dict):
            return res
        return {"ok": True}

    if sid == "plex_primary":
        res = plex_service.catalog_service.action(
            raw_id,
            cmd,
            version_id=version_id,
            audio_id=audio_id,
            subtitle_id=subtitle_id,
            resume_pos=resume_pos,
        )
        # Format response so jellyfin.js understands both queue and play actions cleanly
        if cmd in {"play_next", "play_last"}:
            return {
                "ok": True,
                "action": "queue_only",
                "queued": 1,
                "queue_length": res.get("queue_length", 1),
                "item": res.get("item"),
            }
        return {
            "ok": True,
            "action": "play",
            "now_playing": res.get("now_playing"),
            **({"superseded": True} if player.last_play_superseded() else {}),
        }

    # Custom Jellyfin/Emby or custom Plex server
    detail = get_unified_item_detail(item_id, refresh=False) or {}
    title = str(detail.get("title") or "Media item").strip()
    sub = str(detail.get("subtitle") or "").strip()
    display_title = f"{title} — {sub}" if sub and detail.get("type") == "episode" else title
    thumb = str(detail.get("poster") or detail.get("thumbnail") or "").strip()

    if stype in {"jellyfin", "emby"}:
        mid = str(version_id or "").strip()
        aidx = jellyfin_service._normalize_optional_stream_index(
            audio_id, allow_off=False, field_name="audio_id"
        )
        sidx = jellyfin_service._normalize_optional_stream_index(
            subtitle_id, allow_off=True, field_name="subtitle_id"
        )
        if aidx == "" or sidx == "":
            detail_audio_streams = detail.get("audio_streams")
            detail_sub_streams = detail.get("subtitle_streams")
            if mid and isinstance(detail.get("media_sources"), list):
                matched_src = next(
                    (
                        src
                        for src in detail["media_sources"]
                        if isinstance(src, dict) and str(src.get("id") or "").strip() == mid
                    ),
                    None,
                )
                if isinstance(matched_src, dict):
                    detail_audio_streams = matched_src.get("audio_streams", detail_audio_streams)
                    detail_sub_streams = matched_src.get("subtitle_streams", detail_sub_streams)
            if aidx == "":
                audio_tags = jellyfin_service._effective_audio_lang_list()
                aidx = jellyfin_service._select_preferred_stream_index(
                    detail_audio_streams, audio_tags
                )
            if sidx == "":
                sub_tags, sub_off = jellyfin_service._effective_sub_lang_pref()
                if sub_off:
                    sidx = "-1"
                elif sub_tags:
                    sidx = jellyfin_service._select_preferred_stream_index(
                        detail_sub_streams, sub_tags
                    )
        if cmd in {"play_next", "play_last"}:
            sentinel_url = media_identity.build_jellyfin_sentinel_url(
                raw_id,
                server_id=sid,
                media_source_id=mid,
            )
            queue_entry = {
                "url": sentinel_url,
                "title": display_title,
                "provider": stype,
                "thumbnail": thumb,
                "jellyfin_item_id": raw_id,
                "browse_server_id": sid,
                "browse_server_type": stype,
                "_jellyfin_deferred_resolve": True,
                **({"jellyfin_media_source_id": mid} if mid else {}),
                **({"jellyfin_audio_stream_index": aidx} if aidx != "" else {}),
                **({"jellyfin_subtitle_stream_index": sidx} if sidx != "" else {}),
            }
        else:
            settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else {}
            selected_jf = _resolve_custom_jf_playback_url(
                server,
                raw_id,
                detail=detail,
                media_source_id=mid,
                audio_stream_index=aidx,
                subtitle_stream_index=sidx,
                settings=settings_snapshot if isinstance(settings_snapshot, dict) else {},
            )
            resolved_mid = str(selected_jf.get("media_source_id") or mid).strip()
            psid = str(selected_jf.get("play_session_id") or "").strip()
            queue_entry = {
                "url": str(selected_jf.get("url") or ""),
                "title": display_title,
                "provider": stype,
                "thumbnail": thumb,
                "jellyfin_item_id": raw_id,
                "browse_server_id": sid,
                "browse_server_type": stype,
                "jellyfin_stream_mode": str(selected_jf.get("mode") or "direct"),
                "jellyfin_stream_reason": str(selected_jf.get("reason") or ""),
                **({"jellyfin_media_source_id": resolved_mid} if resolved_mid else {}),
                **({"jellyfin_play_session_id": psid} if psid else {}),
                **({"jellyfin_audio_stream_index": aidx} if aidx != "" else {}),
                **({"jellyfin_subtitle_stream_index": sidx} if sidx != "" else {}),
            }
    else:
        clean_version_id = str(version_id or "").strip()
        clean_audio_id = str(audio_id or "").strip()
        clean_subtitle_id = str(subtitle_id or "").strip()
        versions_avail = detail.get("versions") if isinstance(detail.get("versions"), list) else []
        selected_ver = _select_custom_plex_version_entry(
            sid, versions_avail, clean_version_id
        ) if versions_avail else {}
        if selected_ver:
            if clean_audio_id and not any(
                isinstance(tr, dict) and str(tr.get("id") or "") == clean_audio_id
                for tr in (selected_ver.get("audio_tracks") or [])
            ):
                raise PlexError(
                    "plex_track_unavailable",
                    "The selected Plex media track is no longer available",
                    status_code=409,
                )
            if clean_subtitle_id and clean_subtitle_id not in {"-1", "0", "off"} and not any(
                isinstance(tr, dict) and str(tr.get("id") or "") == clean_subtitle_id
                for tr in (selected_ver.get("subtitle_tracks") or [])
            ):
                raise PlexError(
                    "plex_track_unavailable",
                    "The selected Plex media track is no longer available",
                    status_code=409,
                )
        # Keep a server-aware durable reference so the normal player lifecycle
        # can resolve this source again and send its watch-state reports.
        queue_entry = {
            "url": "https://plex.invalid/item",
            "title": display_title,
            "provider": "plex",
            "thumbnail": thumb,
            "plex_item_id": encode_item_id(sid, raw_id),
            **plex_service.display_metadata(detail, selected_ver),
            "browse_server_id": sid,
            "browse_server_type": "plex",
            **({"plex_part_id": clean_version_id} if clean_version_id else {}),
            **({"plex_audio_id": clean_audio_id} if clean_audio_id else {}),
            **({"plex_subtitle_id": clean_subtitle_id} if clean_subtitle_id else {}),
        }
        if detail.get("runtime_sec"):
            queue_entry["duration_sec"] = detail["runtime_sec"]

    if cmd == "play_next":
        qlen, _snap = playback_service.queue_item_next(queue_entry)
        return {"ok": True, "action": "queue_only", "queued": 1, "queue_length": qlen}
    if cmd == "play_last":
        qlen, _snap = playback_service.queue_item(queue_entry)
        return {"ok": True, "action": "queue_only", "queued": 1, "queue_length": qlen}

    start_pos = (
        float(resume_pos)
        if cmd == "resume" and resume_pos is not None
        else (float(detail["resume_pos"]) if cmd == "resume" and detail.get("resume_pos") else None)
    )
    now = playback_service.play_now(
        queue_entry,
        use_resolver=False,
        cec=False,
        clear_queue=True,
        mode="browse_play",
        start_pos=start_pos,
    )
    return {
        "ok": True,
        "action": "play",
        "now_playing": now,
        "resolved_resume_pos": start_pos,
        **({"superseded": True} if player.last_play_superseded() else {}),
    }


def play_all_unified_series(series_id: str, *, refresh: bool = False) -> dict[str, Any]:
    with playback_service.queue_import():
        return _play_all_unified_series(series_id, refresh=refresh)


def _deferred_episode(ep: dict, server: dict, raw_id: str, plex_session) -> dict:
    """Use the episode listing for display. Resolve streams and tracks at playback."""
    sid = server["id"]
    stype = server["type"]
    title = str(ep.get("title") or "Episode").strip()
    sub = str(ep.get("subtitle") or "").strip()
    thumb = str(ep.get("poster") or ep.get("thumbnail") or "").strip()
    item = {"title": title, "provider": stype, "thumbnail": thumb}
    if sid not in {"jf_primary", "plex_primary"}:
        item.update(browse_server_id=sid, browse_server_type=stype)
        if sub:
            item["title"] = f"{title} — {sub}"

    if stype in {"jellyfin", "emby"}:
        primary = sid == "jf_primary"
        mid = str(ep.get("media_source_id") or "").strip()
        item.update(
            url=media_identity.build_jellyfin_sentinel_url(
                raw_id, server_id="" if primary else sid, media_source_id=mid,
            ),
            jellyfin_item_id=raw_id,
            _jellyfin_deferred_resolve=True,
        )
        if primary:
            item["provider"] = "jellyfin"
            if sub:
                item["channel"] = sub
        if mid:
            item["jellyfin_media_source_id"] = mid
    elif stype == "plex":
        item.update(url="https://plex.invalid/item", **plex_service.display_metadata(ep, {}))
        if sid == "plex_primary":
            plex_service.catalog_service._resolve(plex_session, raw_id, expected_kind="item")
            item.update(plex_item_id=raw_id, plex_server_machine_id=plex_session.machine_id)
            item["title"] = ep.get("_plex_title") or title
            if ep.get("_plex_subtitle"):
                item["subtitle"] = ep["_plex_subtitle"]
            if ep.get("resume_pos"):
                item["resume_pos"] = ep["resume_pos"]
        else:
            if not re.fullmatch(r"/library/metadata/[^/?]+", plex_service._safe_upstream_path(raw_id)):
                raise ValueError("Invalid Plex episode path")
            item["plex_item_id"] = encode_item_id(sid, raw_id)
        if ep.get("runtime_sec"):
            item["duration_sec"] = ep["runtime_sec"]
    else:
        raise ValueError("Unknown episode source")
    return item


def _play_all_unified_series(series_id: str, *, refresh: bool = False) -> dict[str, Any]:
    ep_res = list_unified_series_episodes(series_id, refresh=refresh)
    episodes = ep_res.get("episodes") if isinstance(ep_res, dict) else []
    if not isinstance(episodes, list) or not episodes:
        raise ValueError("No playable episodes found for series")
    first = episodes[0]
    first_id = str(first.get("item_id") or "").strip()
    with playback_service.queue_commit():
        pass
    play_res = perform_unified_action(first_id, "play_now")
    queued = 0
    # A suppressed first play neither replaced the active queue nor started a
    # new session. Leave any existing tail (or stopped queue) untouched.
    cancelled = play_res.get("ok") is False or any(play_res.get(flag) for flag in (
        "superseded", "suppressed_duplicate_ui_action", "suppressed_recent_stop_replay",
        "suppressed_duplicate", "suppressed_duplicate_command",
    ))
    entries = []
    sources = {}
    plex_session = None
    remaining = [] if cancelled else episodes[1:]
    for ep in remaining:
        sid, raw_id = decode_item_id(ep.get("item_id"))
        if not raw_id or ep.get("source_id", sid) != sid or ep.get("type", "episode") != "episode":
            continue
        try:
            if sid not in sources:
                sources[sid] = _find_server_by_id(sid)
                if sid == "plex_primary":
                    plex_session = plex_service.catalog_service.auth_manager.selected_server_session()
            server = sources[sid]
            if not server or not server.get("enabled", True):
                continue
            if sid == "plex_primary" and plex_session is None:
                continue
            entries.append(_deferred_episode(ep, server, raw_id, plex_session))
        except (ValueError, PlexError):
            continue
    if entries and plex_session is not None:
        try:
            plex_service.catalog_service.auth_manager.assert_server_session_current(plex_session)
        except PlexError:
            entries = [item for item in entries if "plex_server_machine_id" not in item]
            cancelled = not entries
    if entries:
        try:
            playback_service.queue_items(entries)
            queued = len(entries)
        except playback_service.QueueImportCancelled:
            cancelled = True
    return {
        "ok": True,
        "series_id": series_id,
        "series_title": str(first.get("series_name") or first.get("title") or "Series"),
        "queued_count": queued,
        "cancelled": cancelled,
        "now_playing": play_res.get("now_playing"),
    }


def _custom_plex_item_source(item_id: str) -> tuple[dict[str, Any], str]:
    sid, raw_path = decode_item_id(item_id)
    server = _find_server_by_id(sid)
    path = plex_service._safe_upstream_path(raw_path)
    if (
        not server or sid in {"jf_primary", "plex_primary"}
        or server.get("type") != "plex" or not server.get("enabled", True)
        or not re.fullmatch(r"/library/metadata/[^/?]+", path)
    ):
        raise PlexError("plex_invalid_reference", "Custom Plex item is unavailable", status_code=404)
    return server, path


def _custom_plex_stream_signature(
    server: dict[str, Any], part_path: str, exp: int
) -> str:
    sid = str(server.get("id") or "").strip()
    srv_url = str(server.get("server_url") or "").strip().rstrip("/")
    tok = str(server.get("token") or server.get("api_key") or "").strip()
    tok_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    msg = f"{sid}\n{srv_url}\n{tok_hash}\n{part_path}\n{int(exp)}".encode("utf-8")
    return hmac.new(_CUSTOM_STREAM_SECRET, msg, hashlib.sha256).hexdigest()


def _extract_jf_video_detail(
    detail: dict[str, Any] | None, *, media_source_id: str = ""
) -> dict[str, Any]:
    if not isinstance(detail, dict):
        return {}
    mid = str(media_source_id or "").strip()
    src_detail = detail
    if mid and isinstance(detail.get("media_sources"), list):
        matched = next(
            (
                s
                for s in detail["media_sources"]
                if isinstance(s, dict) and str(s.get("id") or "").strip() == mid
            ),
            None,
        )
        # The selected version can report dimensions and FPS without a codec.
        if isinstance(matched, dict):
            src_detail = matched
    out: dict[str, Any] = {}
    for key in (
        "video_codec",
        "video_height",
        "video_width",
        "video_fps",
        "video_bit_depth",
        "video_bitrate",
        "video_profile",
        "video_range",
        "video_range_type",
        "dv_profile",
    ):
        if key in src_detail and src_detail.get(key) is not None:
            out[key] = src_detail.get(key)
    return out


def _resolve_custom_jf_playback_url(
    server: dict[str, Any],
    item_id: str,
    *,
    detail: dict[str, Any] | None = None,
    media_source_id: str = "",
    audio_stream_index: str = "",
    subtitle_stream_index: str = "",
    settings: dict[str, Any] | None = None,
) -> dict[str, str]:
    iid = str(item_id or "").strip()
    mid = str(media_source_id or "").strip()
    aidx = str(audio_stream_index or "").strip()
    sidx = str(subtitle_stream_index or "").strip()
    settings_snap = settings if isinstance(settings, dict) else {}
    mode = jellyfin_service.effective_playback_mode(settings_snap)
    try:
        profile = dict(video_profile.get_profile() or {})
    except Exception:
        profile = {}

    video_meta = _extract_jf_video_detail(detail, media_source_id=mid)
    prefer_transcode = False
    reason = "direct_mode"
    if mode == "transcode":
        prefer_transcode = True
        reason = "forced_transcode_mode"
    elif mode == "auto":
        if jellyfin_service.native_auto_transcode_guard_active(profile=profile):
            prefer_transcode = True
            reason = "native_auto_transcode"
        elif not isinstance(detail, dict) or not detail:
            prefer_transcode = True
            reason = "auto_no_detail"
        else:
            # Even codec-less versions can exceed the display cap.
            prefer_transcode, reason = jellyfin_service.auto_prefers_transcode(
                item_detail=video_meta, profile=profile, settings=settings_snap,
            )
            if not prefer_transcode and isinstance(detail, dict):
                sub_tc, sub_reason = jellyfin_service._subtitle_requires_transcode(detail, sidx)
                if sub_tc:
                    prefer_transcode = True
                    reason = sub_reason

    if not prefer_transcode:
        base, token, _uid = _resolve_custom_jf_auth(server)
        if not base:
            raise ValueError("Server URL not configured")
        stream_url = f"{base}/Videos/{_urlparse.quote(iid, safe='')}/stream?static=true"
        if token:
            stream_url += f"&api_key={_urlparse.quote(token, safe='')}"
        stream_url = jellyfin_service.apply_media_source_param(stream_url, media_source_id=mid)
        stream_url = jellyfin_service.apply_stream_params(
            stream_url,
            audio_stream_index=aidx,
            subtitle_stream_index=sidx,
        )
        return {
            "url": stream_url,
            "mode": "direct",
            "reason": reason,
            "media_source_id": mid,
            "play_session_id": "",
        }

    cap_height, target_bitrate = jellyfin_service.transcode_target_limits(
        profile=profile, settings=settings_snap
    )

    def _post_playback_info(base: str, token: str, uid: str) -> Any:
        endpoint = f"{base}/Items/{_urlparse.quote(iid, safe='')}/PlaybackInfo"
        if uid:
            endpoint += f"?UserId={_urlparse.quote(uid, safe='')}"
        pb_body: dict[str, Any] = {
            "UserId": uid or None,
            "EnableDirectPlay": False,
            "EnableDirectStream": False,
            "EnableTranscoding": True,
            "DeviceProfile": jellyfin_receiver.build_playback_device_profile(
                prefer_transcode=True,
                max_streaming_bitrate=target_bitrate,
            ),
        }
        if mid:
            pb_body["MediaSourceId"] = mid
        if aidx != "":
            try:
                pb_body["AudioStreamIndex"] = int(aidx)
            except Exception:
                pass
        if sidx != "":
            try:
                pb_body["SubtitleStreamIndex"] = int(sidx)
            except Exception:
                pass
        if cap_height > 0:
            pb_body["MaxHeight"] = cap_height
        if video_profile.is_pi4(profile):
            pb_body["MaxFramerate"] = video_profile.PI4_MAX_FPS
            pb_body["EnableVideoStreamCopy"] = False
        if target_bitrate > 0:
            pb_body["MaxStreamingBitrate"] = target_bitrate
        return _custom_jf_post_json(endpoint, pb_body, token=token, timeout=5.0)

    data: dict[str, Any] = {}
    base = ""
    token = ""
    try:
        raw_pb, base, token, _uid = _call_custom_jf_with_reauth(server, _post_playback_info)
        if isinstance(raw_pb, dict):
            data = raw_pb
    except Exception:
        base, token, _uid = _resolve_custom_jf_auth(server)
    if not base:
        raise ValueError("Server URL not configured")

    media_sources = (
        data.get("MediaSources") if isinstance(data.get("MediaSources"), list) else []
    )
    dict_sources = [s for s in media_sources if isinstance(s, dict)]
    matched_src = next(
        (
            src
            for src in dict_sources
            if mid
            and (
                str(src.get("Id") or "").strip() == mid
                or str(src.get("MediaSourceId") or "").strip() == mid
            )
        ),
        None,
    )
    selected_src = (
        matched_src
        if matched_src is not None
        else next((s for s in dict_sources if s.get("TranscodingUrl")), dict_sources[0] if dict_sources else {})
    )
    rel_url = str((selected_src or {}).get("TranscodingUrl") or "").strip()
    out_mid = str(
        (selected_src or {}).get("Id") or (selected_src or {}).get("MediaSourceId") or mid
    ).strip()
    psid = str(data.get("PlaySessionId") or "").strip() or jellyfin_service._extract_play_session_id_from_url(rel_url)
    if not rel_url:
        rel_url = jellyfin_service.build_item_transcode_url(
            iid,
            server_url=base,
            api_key=token,
            media_source_id=out_mid,
            audio_stream_index=aidx,
            subtitle_stream_index=sidx,
            max_height=(cap_height if cap_height > 0 else None),
            max_streaming_bitrate=target_bitrate,
            device_id=_custom_jf_device_id(),
        )
        if not psid:
            psid = jellyfin_service._extract_play_session_id_from_url(rel_url)
    rel_url = jellyfin_service.normalize_source_url(rel_url, server_url=base, api_key=token)
    if psid and not jellyfin_service._extract_play_session_id_from_url(rel_url):
        sep = "&" if "?" in rel_url else "?"
        rel_url = f"{rel_url}{sep}PlaySessionId={_urlparse.quote(psid, safe='')}"
    rel_url = jellyfin_service.apply_stream_params(
        rel_url, audio_stream_index=aidx, subtitle_stream_index=sidx
    )
    rel_url = jellyfin_service.apply_media_source_param(rel_url, media_source_id=out_mid)
    if cap_height > 0:
        rel_url = jellyfin_service.apply_transcode_url_limits(
            rel_url,
            max_height=cap_height,
            pi4=video_profile.is_pi4(profile),
        )
    return {
        "url": rel_url,
        "mode": "transcode",
        "reason": reason,
        "media_source_id": out_mid,
        "play_session_id": psid,
    }


def resolve_playback_item(
    item: dict[str, Any],
    *,
    start_pos: float | None = None,
) -> dict[str, Any]:
    """Resolve a deferred custom-server ``jellyfin.invalid`` sentinel into a playable URL."""
    raw_url = str(item.get("url") or "").strip()
    parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(raw_url) or {}
    sid = str(item.get("browse_server_id") or parsed_sentinel.get("server_id") or "").strip()
    raw_id = str(item.get("jellyfin_item_id") or parsed_sentinel.get("item_id") or "").strip()
    if not raw_id:
        if media_identity.is_sentinel_media_url(raw_url) == "jellyfin":
            raise ValueError("Custom Jellyfin sentinel item is missing jellyfin_item_id")
        return dict(item)
    server = _find_server_by_id(sid)
    stype = str((server or {}).get("type") or "").strip().lower()
    if not server or stype not in {"jellyfin", "emby"}:
        raise RuntimeError(f"Custom Jellyfin server {sid!r} not found")

    mid = str(item.get("jellyfin_media_source_id") or parsed_sentinel.get("media_source_id") or "").strip()
    try:
        detail = get_unified_item_detail(encode_item_id(sid, raw_id), refresh=False) or {}
    except Exception:
        detail = {}
    if not mid and isinstance(detail, dict):
        mid = str(detail.get("media_source_id") or "").strip()

    raw_audio = item.get("jellyfin_audio_stream_index")
    raw_sub = item.get("jellyfin_subtitle_stream_index")
    aidx = str(raw_audio).strip() if raw_audio is not None and str(raw_audio).strip() != "" else ""
    sidx = str(raw_sub).strip() if raw_sub is not None and str(raw_sub).strip() != "" else ""
    if (aidx == "" or sidx == "") and isinstance(detail, dict):
        detail_audio_streams = detail.get("audio_streams")
        detail_sub_streams = detail.get("subtitle_streams")
        if mid and isinstance(detail.get("media_sources"), list):
            matched_src = next(
                (
                    src
                    for src in detail["media_sources"]
                    if isinstance(src, dict) and str(src.get("id") or "").strip() == mid
                ),
                None,
            )
            if isinstance(matched_src, dict):
                detail_audio_streams = matched_src.get("audio_streams", detail_audio_streams)
                detail_sub_streams = matched_src.get("subtitle_streams", detail_sub_streams)
        if aidx == "":
            audio_tags = jellyfin_service._effective_audio_lang_list()
            aidx = jellyfin_service._select_preferred_stream_index(
                detail_audio_streams, audio_tags
            )
        if sidx == "":
            sub_tags, sub_off = jellyfin_service._effective_sub_lang_pref()
            if sub_off:
                sidx = "-1"
            elif sub_tags:
                sidx = jellyfin_service._select_preferred_stream_index(
                    detail_sub_streams, sub_tags
                )

    settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else {}
    selected = _resolve_custom_jf_playback_url(
        server,
        raw_id,
        detail=detail if isinstance(detail, dict) else None,
        media_source_id=mid,
        audio_stream_index=aidx,
        subtitle_stream_index=sidx,
        settings=settings_snapshot if isinstance(settings_snapshot, dict) else {},
    )
    resolved_url = str(selected.get("url") or "").strip()
    if not resolved_url or media_identity.is_sentinel_media_url(resolved_url) == "jellyfin":
        raise RuntimeError("Custom Jellyfin playback resolution did not produce a stream URL")

    out = dict(item)
    out.pop("_jellyfin_deferred_resolve", None)
    out["url"] = resolved_url
    out["provider"] = stype
    out["jellyfin_item_id"] = raw_id
    out["browse_server_id"] = sid
    out["browse_server_type"] = stype
    out["jellyfin_stream_mode"] = str(selected.get("mode") or "direct")
    out["jellyfin_stream_reason"] = str(selected.get("reason") or "")
    final_mid = str(selected.get("media_source_id") or mid).strip()
    if final_mid:
        out["jellyfin_media_source_id"] = final_mid
    psid = str(selected.get("play_session_id") or "").strip()
    if psid:
        out["jellyfin_play_session_id"] = psid
    if aidx != "":
        out["jellyfin_audio_stream_index"] = aidx
    if sidx != "":
        out["jellyfin_subtitle_stream_index"] = sidx
    current_title = str(out.get("title") or "").strip()
    if (
        (not current_title or current_title == raw_url or current_title.startswith("Jellyfin item "))
        and isinstance(detail, dict)
        and detail.get("title")
    ):
        d_title = str(detail.get("title") or "").strip()
        d_sub = str(detail.get("subtitle") or "").strip()
        out["title"] = f"{d_title} — {d_sub}" if d_sub and detail.get("type") == "episode" else d_title
    if not out.get("thumbnail") and isinstance(detail, dict):
        d_thumb = str(detail.get("poster") or detail.get("thumbnail") or "").strip()
        if d_thumb:
            out["thumbnail"] = d_thumb
            try:
                attach_local_thumbnail(out)
            except Exception:
                pass
    if start_pos is None and out.get("resume_pos") is None and isinstance(detail, dict):
        if detail.get("resume_pos") is not None:
            try:
                out["resume_pos"] = float(detail["resume_pos"])
            except Exception:
                pass
    return out


_CUSTOM_JF_EVENT_PATHS = {
    "start": "/Sessions/Playing",
    "progress": "/Sessions/Playing/Progress",
    "stopped": "/Sessions/Playing/Stopped",
}

CUSTOM_JF_PROGRESS_INTERVAL_SEC = 10.0
_CUSTOM_JF_PROGRESS_LOCK = threading.Lock()
_CUSTOM_JF_PROGRESS_STOP: threading.Event | None = None
_CUSTOM_JF_PROGRESS_THREAD: threading.Thread | None = None


def ensure_custom_jf_progress_ticker(interval_sec: float | None = None) -> None:
    """Start the demand-driven periodic progress thread while custom Jellyfin playback is active."""
    global _CUSTOM_JF_PROGRESS_STOP, _CUSTOM_JF_PROGRESS_THREAD
    with _CUSTOM_JF_PROGRESS_LOCK:
        if _CUSTOM_JF_PROGRESS_THREAD is not None and _CUSTOM_JF_PROGRESS_THREAD.is_alive():
            return
        stop_ev = threading.Event()
        wait_sec = max(
            0.05,
            float(CUSTOM_JF_PROGRESS_INTERVAL_SEC if interval_sec is None else interval_sec),
        )

        def _worker() -> None:
            global _CUSTOM_JF_PROGRESS_STOP, _CUSTOM_JF_PROGRESS_THREAD
            try:
                while not stop_ev.wait(wait_sec):
                    try:
                        res = report_active_custom_jf_progress()
                    except Exception:
                        res = None
                    if not isinstance(res, dict) or not res.get("handled"):
                        break
            finally:
                with _CUSTOM_JF_PROGRESS_LOCK:
                    if _CUSTOM_JF_PROGRESS_THREAD is threading.current_thread():
                        _CUSTOM_JF_PROGRESS_THREAD = None
                        _CUSTOM_JF_PROGRESS_STOP = None

        thread = threading.Thread(
            target=_worker,
            daemon=True,
            name="relaytv-custom-jf-progress",
        )
        _CUSTOM_JF_PROGRESS_STOP = stop_ev
        _CUSTOM_JF_PROGRESS_THREAD = thread
        thread.start()


def stop_background_workers(timeout: float = 1.0) -> None:
    """Stop custom-server background ticker threads cleanly (shutdown / test isolation)."""
    global _CUSTOM_JF_PROGRESS_STOP, _CUSTOM_JF_PROGRESS_THREAD
    with _CUSTOM_JF_PROGRESS_LOCK:
        stop_ev = _CUSTOM_JF_PROGRESS_STOP
        thread = _CUSTOM_JF_PROGRESS_THREAD
        _CUSTOM_JF_PROGRESS_STOP = None
        _CUSTOM_JF_PROGRESS_THREAD = None
        if stop_ev is not None:
            stop_ev.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=max(0.05, float(timeout)))


def report_custom_jellyfin_playback_event(
    now: dict[str, Any] | None,
    event: str,
    payload: dict[str, Any] | None = None,
) -> bool:
    """Report playback start/progress/stopped back to a custom Jellyfin/Emby server."""
    if not isinstance(now, dict) or not isinstance(payload, dict) or not payload:
        return False
    event_norm = str(event or "").strip().lower()
    epath = _CUSTOM_JF_EVENT_PATHS.get(event_norm)
    if not epath:
        return False
    if event_norm == "stopped":
        with _CUSTOM_JF_PROGRESS_LOCK:
            if _CUSTOM_JF_PROGRESS_STOP is not None:
                _CUSTOM_JF_PROGRESS_STOP.set()
    parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(now.get("url")) or {}
    sid = str(now.get("browse_server_id") or parsed_sentinel.get("server_id") or "").strip()
    if not sid or sid in {"jf_primary", "plex_primary", "external"}:
        return False
    server = _find_server_by_id(sid)
    if (
        not server
        or not server.get("enabled", True)
        or str(server.get("type") or "").strip().lower() not in {"jellyfin", "emby"}
    ):
        return False
    post_ok = False
    try:
        def _send(base: str, token: str, _uid: str) -> Any:
            return _custom_jf_post_json(f"{base}{epath}", payload, token=token, timeout=3.0)

        _call_custom_jf_with_reauth(server, _send)
        post_ok = True
        if event_norm == "start":
            ensure_custom_jf_progress_ticker()
    except Exception as exc:
        logger.debug("custom_jf_report_failed server=%s event=%s err=%s", sid, event, _safe_error(exc))

    delete_ok = False
    if event_norm == "stopped":
        psid = str(
            payload.get("PlaySessionId")
            or now.get("jellyfin_play_session_id")
            or jellyfin_service._extract_play_session_id_from_url(str(now.get("url") or ""))
            or ""
        ).strip()
        if psid:
            dev_id = str(
                now.get("jellyfin_transcode_device_id")
                or jellyfin_service._extract_device_id_from_url(str(now.get("url") or ""))
                or _custom_jf_device_id()
            ).strip()
            if dev_id:
                query = _urlparse.urlencode({"deviceId": dev_id, "playSessionId": psid})

                def _delete_enc(base: str, token: str, _uid: str) -> Any:
                    _custom_jf_delete(
                        f"{base}/Videos/ActiveEncodings?{query}",
                        token=token,
                        timeout=3.0,
                    )
                    return True

                try:
                    _call_custom_jf_with_reauth(server, _delete_enc)
                    delete_ok = True
                except Exception as exc:
                    logger.debug(
                        "custom_jf_delete_encodings_failed server=%s err=%s",
                        sid,
                        _safe_error(exc),
                    )
    return post_ok or delete_ok


def report_active_custom_jf_progress() -> dict[str, object]:
    """Report periodic progress for active custom Jellyfin/Emby playback if applicable."""
    with state.SESSION_LOCK:
        now = dict(state.NOW_PLAYING) if isinstance(state.NOW_PLAYING, dict) else None
    if not now or not jellyfin_service._is_custom_jellyfin_item(now):
        return {"handled": False}
    payload = jellyfin_service._build_progress_payload_for_now(now)
    if not isinstance(payload, dict) or not payload:
        return {"handled": True, "ok": False, "reason": "not_playing"}
    ok = report_custom_jellyfin_playback_event(now, "progress", payload)
    return {
        "handled": True,
        "ok": ok,
        "custom_server_id": str(now.get("browse_server_id") or ""),
    }


def _select_custom_plex_version_entry(
    server_id: str,
    versions: list[dict[str, Any]],
    version_id: str,
) -> dict[str, Any]:
    wanted = str(version_id or "").strip()
    if not wanted:
        return versions[0] if versions else {}
    dec_srv, dec_val = decode_item_id(wanted)
    if dec_srv not in {server_id, "jf_primary"}:
        raise PlexError("plex_invalid_reference", "Invalid Plex media version", status_code=404)
    for ver in versions:
        if not isinstance(ver, dict):
            continue
        ver_id = str(ver.get("id") or "")
        _vsrv, ver_path = decode_item_id(ver_id)
        if (
            wanted == ver_id
            or dec_val == ver_path
            or wanted == str(ver.get("media_id") or "")
            or wanted == str(ver.get("part_id") or "")
        ):
            return ver
    raise PlexError("plex_media_unavailable", "Requested Plex media version not found", status_code=404)


def _select_custom_plex_raw_part(
    server_id: str,
    raw: dict[str, Any],
    *,
    version_id: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    wanted = str(version_id or "").strip()
    if not wanted:
        part, media, _mi, _pi = plex_service.PlexCatalogService._select_playback_part(raw)
        return part, media
    dec_srv, dec_val = decode_item_id(wanted)
    if dec_srv not in {server_id, "jf_primary"}:
        raise PlexError("plex_invalid_reference", "Invalid Plex media version", status_code=404)
    wanted_path = plex_service._safe_upstream_path(dec_val) if dec_val.startswith("/") else ""
    media_values = raw.get("Media") if isinstance(raw.get("Media"), list) else []
    for media in media_values:
        if not isinstance(media, dict):
            continue
        media_id = str(media.get("id") or "").strip()
        parts = media.get("Part") if isinstance(media.get("Part"), list) else []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("accessible") is False or part.get("exists") is False:
                continue
            candidate_path = plex_service._safe_upstream_path(part.get("key"))
            if not candidate_path or not candidate_path.startswith("/library/parts/"):
                continue
            part_id = str(part.get("id") or "").strip()
            if (
                (wanted_path and candidate_path == wanted_path)
                or (media_id and wanted in {media_id, dec_val})
                or (part_id and wanted in {part_id, dec_val})
            ):
                return part, media
    raise PlexError("plex_media_unavailable", "Requested Plex media version not found", status_code=404)


def resolve_custom_plex_playback_item(
    item: dict[str, Any],
    *,
    start_pos: float | None = None,
) -> dict[str, Any]:
    server, path = _custom_plex_item_source(str(item.get("plex_item_id") or ""))
    sid = str(server["id"])
    client = _custom_plex_client(server)
    payload = client.get(path, query={"includeGuids": 1, "includeExtras": 0})
    records = (payload.get("MediaContainer") or {}).get("Metadata") or []
    if not records or records[0].get("type") not in {"movie", "episode"}:
        raise PlexError("plex_not_found", "Custom Plex media item not found", status_code=404)
    version_id = str(item.get("plex_part_id") or item.get("version_id") or "").strip()
    part, media = _select_custom_plex_raw_part(sid, records[0], version_id=version_id)
    part_path = plex_service._safe_upstream_path(part.get("key"))
    if not part_path.startswith("/library/parts/"):
        raise PlexError("plex_media_unavailable", "Plex media part is unavailable", status_code=502)

    audio_id = str(item.get("plex_audio_id") or "").strip()
    subtitle_id = str(item.get("plex_subtitle_id") or "").strip()
    selected_audio_lang = str(item.get("audio_language") or "").strip()
    selected_sub_lang = str(item.get("subtitle_language") or "").strip()
    streams = part.get("Stream") if isinstance(part.get("Stream"), list) else []
    settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else {}
    if not isinstance(settings_snapshot, dict):
        settings_snapshot = {}

    matched_audio: dict[str, Any] | None = None
    matched_sub: dict[str, Any] | None = None
    eff_audio_id = ""
    eff_sub_id = ""

    if audio_id:
        matched_audio = next(
            (
                s
                for s in streams
                if isinstance(s, dict)
                and _safe_int(s.get("streamType")) == 2
                and str(s.get("id") or "").strip() == audio_id
            ),
            None,
        )
        if matched_audio is None:
            raise PlexError(
                "plex_track_unavailable",
                "The selected Plex audio track is unavailable",
                status_code=409,
            )
        eff_audio_id = audio_id
        selected_audio_lang = plex_service.PlexCatalogService._stream_language_label(matched_audio)
    else:
        audio_tags, _ = config.parse_media_lang_priority(
            settings_snapshot.get("audio_lang"), allow_off=False
        )
        matched_audio = plex_service.PlexCatalogService._match_preferred_stream(
            part, audio_tags, stream_type=2
        )
        if matched_audio is not None:
            selected_audio_lang = plex_service.PlexCatalogService._stream_language_label(
                matched_audio
            )
            if not plex_service.PlexCatalogService._is_default_stream(
                part, matched_audio, stream_type=2
            ):
                eff_audio_id = str(matched_audio.get("id") or "").strip()

    if subtitle_id:
        if subtitle_id in {"-1", "0", "off"}:
            selected_sub_lang = "off"
        else:
            matched_sub = next(
                (
                    s
                    for s in streams
                    if isinstance(s, dict)
                    and _safe_int(s.get("streamType")) == 3
                    and str(s.get("id") or "").strip() == subtitle_id
                ),
                None,
            )
            if matched_sub is None:
                raise PlexError(
                    "plex_track_unavailable",
                    "The selected Plex subtitle track is unavailable",
                    status_code=409,
                )
            eff_sub_id = subtitle_id
            selected_sub_lang = plex_service.PlexCatalogService._stream_language_label(matched_sub)
    else:
        sub_tags, sub_off = config.parse_media_lang_priority(
            settings_snapshot.get("sub_lang"), allow_off=True
        )
        if sub_off:
            selected_sub_lang = "off"
        elif sub_tags:
            matched_sub = plex_service.PlexCatalogService._match_preferred_stream(
                part, sub_tags, stream_type=3
            )
            if matched_sub is not None:
                selected_sub_lang = plex_service.PlexCatalogService._stream_language_label(
                    matched_sub
                )
                eff_sub_id = str(matched_sub.get("id") or "").strip()

    configured_mode = str(settings_snapshot.get("plex_playback_mode") or "auto").strip().lower()
    playback_mode = (
        configured_mode if configured_mode in plex_service.PLEX_PLAYBACK_MODES else "auto"
    )
    max_bitrate = _safe_int(settings_snapshot.get("plex_max_bitrate")) or 0
    if max_bitrate not in {4000, 8000, 12000, 20000}:
        max_bitrate = 0

    # "Subtitles off" names no stream; mpv handles it without a conversion.
    has_explicit_tracks = bool(audio_id or (subtitle_id and eff_sub_id))
    if playback_mode == "direct" and has_explicit_tracks:
        raise PlexError(
            "plex_track_requires_transcode",
            "Plex track selection requires Automatic or Always transcode playback",
            status_code=400,
        )
    profile_requires_transcode = (
        playback_mode == "auto"
        and plex_service.PlexCatalogService._profile_requires_transcode(media, part)
    )
    # An unknown bitrate cannot be shown to fit under the cap, so ask the server.
    media_bitrate = _safe_int(media.get("bitrate")) or 0
    may_exceed_bitrate = (
        playback_mode == "auto"
        and max_bitrate > 0
        and not 0 < media_bitrate <= max_bitrate
    )
    needs_transcode = playback_mode != "direct" and (
        playback_mode == "transcode"
        or profile_requires_transcode
        or has_explicit_tracks
        or may_exceed_bitrate
    )
    # This TV cannot play the original file, or was told not to: with no
    # conversion there is nothing to fall back to.
    conversion_required = playback_mode == "transcode" or profile_requires_transcode

    stream_mode = "direct"
    signed_target_path = part_path
    transcode_session_id = ""
    if needs_transcode:
        media_list = records[0].get("Media") if isinstance(records[0].get("Media"), list) else []
        media_index = 0
        part_index = 0
        for mi, m_entry in enumerate(media_list):
            if m_entry is media or (
                isinstance(m_entry, dict) and str(m_entry.get("id") or "") == str(media.get("id") or "")
            ):
                media_index = mi
                p_list = m_entry.get("Part") if isinstance(m_entry.get("Part"), list) else []
                for pi, p_entry in enumerate(p_list):
                    if p_entry is part or (
                        isinstance(p_entry, dict) and str(p_entry.get("key") or "") == str(part.get("key") or "")
                    ):
                        part_index = pi
                        break
                break
        item_key = plex_service._safe_upstream_path(records[0].get("key") or path) or path
        session_id = str(uuid.uuid4())
        # Only the bitrate is in question here, so the server may still answer
        # that the original fits. Automatic track preferences then stay with
        # mpv and join the query only if a conversion is really needed.
        can_direct_play = not conversion_required and not has_explicit_tracks
        catalog = plex_service.catalog_service

        def _decide(*, direct_play: bool) -> tuple[str, dict[str, object]]:
            query = catalog._transcode_query(
                item_key,
                media_index=media_index,
                part_index=part_index,
                session_id=session_id,
                start_pos=start_pos,
                direct_play=direct_play,
                media=media,
                max_bitrate=max_bitrate,
                audio_stream_id="" if direct_play else eff_audio_id,
                subtitle_stream_id="" if direct_play else eff_sub_id,
            )
            payload = client.get(plex_service.TRANSCODE_DECISION_PATH, query=query)
            return catalog._decision_from_payload(payload, query), query

        try:
            decision, decision_query = _decide(direct_play=can_direct_play)
            needs_conversion_requery = can_direct_play and (
                bool(eff_audio_id or eff_sub_id)
                or (decision == "transcode" and any(v > 0 for v in catalog._transcode_target_limits()))
            )
            if decision != "direct" and needs_conversion_requery:
                decision, decision_query = _decide(direct_play=False)
            if decision != "direct":
                stream_mode = decision
                signed_target_path = (
                    f"{plex_service.TRANSCODE_START_PATH}?{_urlparse.urlencode(decision_query)}"
                )
                transcode_session_id = session_id
        except Exception as exc:
            if conversion_required:
                if isinstance(exc, PlexError):
                    raise
                raise PlexError(
                    "plex_media_incompatible",
                    "Plex could not prepare this item for transcode playback",
                    status_code=502,
                ) from None
            # The original is playable here, and mpv selects tracks by the
            # language recorded below.
            logger.warning(
                "custom_plex_decision_failed server=%s fallback=direct err=%s",
                sid,
                _safe_error(exc),
            )

    if transcode_session_id:
        with _CUSTOM_PLEX_TRANSCODE_LOCK:
            _sweep_unopened_custom_plex_transcodes_locked(time.time())
            _CUSTOM_PLEX_TRANSCODE_SESSIONS[(sid, transcode_session_id)] = (
                _CustomPlexTranscodeEntry(
                    server_id=sid,
                    session_id=transcode_session_id,
                    created_at=time.time(),
                )
            )

    exp = int(time.time()) + CUSTOM_STREAM_TTL_SEC
    sig = _custom_plex_stream_signature(server, signed_target_path, exp)
    url = (
        f"http://127.0.0.1:{config.server_port()}/browse/stream/{_urlparse.quote(sid, safe='')}"
        f"?path={_urlparse.quote(signed_target_path, safe='')}&exp={exp}&sig={sig}"
    )
    resolved: dict[str, Any] = {
        **item,
        **plex_service.display_metadata(records[0], media),
        "url": url,
        "browse_server_id": sid,
        "browse_server_type": "plex",
        "plex_stream_mode": stream_mode,
        "plex_container": str(media.get("container") or part.get("container") or ""),
        "plex_video_codec": str(media.get("videoCodec") or ""),
        "plex_audio_codec": str(media.get("audioCodec") or ""),
    }
    if selected_audio_lang:
        resolved["audio_language"] = selected_audio_lang
    if selected_sub_lang:
        resolved["subtitle_language"] = selected_sub_lang
    duration = _safe_float(records[0].get("duration"))
    if duration and duration > 0:
        resolved["duration_sec"] = duration / 1000.0
    return resolved


def report_custom_plex_timeline(
    now: dict[str, Any], *, playback_state: str,
    position_sec: float | None = None, duration_sec: float | None = None,
) -> bool:
    server, path = _custom_plex_item_source(str(now.get("plex_item_id") or ""))
    client = _custom_plex_client(server)
    position = _safe_float(position_sec if position_sec is not None else now.get("resume_pos")) or 0
    duration = _safe_float(duration_sec if duration_sec is not None else now.get("duration_sec")) or 0
    client.request_no_content("POST", "/:/timeline", query={
        "ratingKey": path.rsplit("/", 1)[1], "key": path,
        "identifier": "com.plexapp.plugins.library", "state": playback_state,
        "time": max(0, int(position * 1000)), "duration": max(0, int(duration * 1000)),
    })
    return True


_JF_IMAGE_PATH = re.compile(r"/Items/[A-Za-z0-9_-]+/Images/(?:Primary|Backdrop/[0-9]+)\Z")
_ARTWORK_FIELDS = {"thumbnail", "poster", "backdrop", "image", "art"}


def public_browse_payload(payload: Any) -> Any:
    """Keep credentials internal while preserving browser access to artwork."""
    artwork_servers = {}
    for server in _collect_configured_servers(include_disabled=True):
        base = str(server.get("server_url") or "").rstrip("/")
        if base and server.get("type") in {"jellyfin", "emby"}:
            artwork_servers.setdefault(base, _urlparse.quote(str(server["id"]), safe=""))

    # Posters, thumbnails and alternate sources often repeat an image.
    @lru_cache(maxsize=128)
    def artwork_url(raw: str) -> str:
        base, marker, tail = raw.partition("?")[0].partition("#")[0].rpartition("/Items/")
        if marker and base in artwork_servers and _JF_IMAGE_PATH.fullmatch(marker + tail):
            parts = _urlparse.urlsplit(raw[len(base):])
            query = [(key, value) for key, value in _urlparse.parse_qsl(parts.query) if key == "tag"]
            path = parts.path + ("?" + _urlparse.urlencode(query) if query else "")
            return f"/browse/artwork/{artwork_servers[base]}?path={_urlparse.quote(path, safe='')}"
        return public_media.sanitize_public_url(raw)

    def visit(value, depth=0, *, nested=False):
        if depth > public_media._MAX_PUBLIC_SANITIZE_DEPTH:
            return None
        if isinstance(value, list):
            out = []
            for entry in value:
                if isinstance(entry, str):
                    out.extend(public_media._sanitize_nested_value([entry]))
                else:
                    out.append(visit(entry, depth + 1, nested=nested))
            return out
        if not isinstance(value, dict):
            return value
        # Let the shared policy filter keys (including private containers and
        # IPTV URLs) before descending. Never sanitize an entire subtree again
        # at each ancestor, or promote a nested resolved_source_url to a URL.
        fields = {}
        children = {}
        artwork = {}
        for key, raw in value.items():
            if nested and key in {"resolved_source_url", "_resolved_source_url"}:
                continue
            if isinstance(raw, (list, dict)):
                children[key] = raw
                fields[key] = None
            elif key in _ARTWORK_FIELDS and isinstance(raw, str):
                # Only these fixed artwork keys use the proxy policy above.
                url = artwork_url(raw)
                if url or (key == "backdrop" and not raw):
                    artwork[key] = url
            else:
                fields[key] = raw
        safe = public_media.public_media_item(fields)
        safe.update(artwork)
        for key, child in children.items():
            if key in safe:
                safe[key] = visit(child, depth + 1, nested=True)
        return safe

    return visit(payload)


class _NoArtworkRedirect(_urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_ARTWORK_REDIRECT_OPENER = url_boundary.safe_http_opener(_NoArtworkRedirect())


def fetch_server_artwork(server_id: str, path: str) -> PlexBinaryResponse:
    server = _find_server_by_id(server_id)
    if not server:
        raise PlexError("browse_not_found", "Media server not found", status_code=404)
    if server.get("type") == "plex":
        return fetch_custom_plex_artwork(server_id, path)
    parts = url_boundary.parse_url(path)
    if (
        parts is None or server.get("type") not in {"jellyfin", "emby"}
        or parts.scheme or parts.raw_netloc or parts.fragment
        or not _JF_IMAGE_PATH.fullmatch(parts.path)
        or any(key != "tag" for key, _ in _urlparse.parse_qsl(parts.query, keep_blank_values=True))
    ):
        raise PlexError("browse_invalid_artwork", "Invalid artwork path", status_code=400)
    try:
        def _download(base: str, token: str, _uid: str) -> tuple[bytes, str]:
            req = _urlrequest.Request(base.rstrip("/") + path, headers=_custom_jf_headers(token))
            if not url_boundary.is_syntactically_allowed_outbound_http_url(req.full_url):
                raise ValueError("Blocked unsafe artwork URL")
            if _urlrequest.urlopen is not _ORIG_URLOPEN:
                if not url_boundary.is_allowed_outbound_http_url(req.full_url):
                    raise ValueError("Blocked unsafe artwork URL")
                open_artwork = _urlrequest.urlopen(req, timeout=5.0)
            else:
                open_artwork = _NO_ARTWORK_REDIRECT_OPENER.open(req, timeout=5.0)
            with open_artwork as response:
                body = response.read(MAX_BINARY_RESPONSE_BYTES + 1)
                media_type = (
                    str(response.headers.get("Content-Type") or "")
                    .partition(";")[0]
                    .strip()
                    .lower()
                )
            return body, media_type

        if server_id == "jf_primary":
            base, token, uid, _generation = jellyfin_receiver._catalog_request_inputs()
            body, media_type = _download(base, token, uid)
        else:
            fetched, _base, _token, _uid = _call_custom_jf_with_reauth(server, _download)
            if fetched is None:
                raise ValueError("Custom media server URL unavailable")
            body, media_type = fetched
        if not body or len(body) > MAX_BINARY_RESPONSE_BYTES or media_type not in SAFE_IMAGE_TYPES:
            reason = "empty" if not body else (
                "oversize" if len(body) > MAX_BINARY_RESPONSE_BYTES else "unsupported_type"
            )
            logger.warning("artwork_failure reason=%s", reason)
            raise PlexError("browse_artwork_unavailable", "Media artwork is unavailable", status_code=502)
    except _urlerror.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        try:
            exc.close()
        except Exception:
            pass
        # Do not log the request, upstream response, or URL. A missing poster
        # is normal on sparse libraries, so keep per-image diagnostics at debug.
        logger.debug("artwork_failure reason=upstream upstream_status=%d", code)
        if code == 404:
            raise PlexError(
                "browse_artwork_not_found", "Media artwork not found", status_code=404, upstream_status=code
            ) from None
        raise PlexError(
            "browse_artwork_unavailable", "Media artwork is unavailable", status_code=502, upstream_status=code
        ) from None
    except PlexError as exc:
        if exc.status_code == 404 or exc.code == "browse_artwork_unavailable":
            raise
        logger.debug("artwork_failure reason=server")
        raise PlexError("browse_artwork_unavailable", "Media artwork is unavailable", status_code=502) from None
    except Exception as exc:
        logger.debug("artwork_failure reason=fetch error_type=%s", type(exc).__name__)
        raise PlexError("browse_artwork_unavailable", "Media artwork is unavailable", status_code=502) from None
    return PlexBinaryResponse(body=body, content_type=media_type)


def fetch_custom_plex_artwork(server_id: str, path: str) -> PlexBinaryResponse:
    server = _find_server_by_id(server_id)
    if not server or str(server.get("type") or "").lower() != "plex":
        raise PlexError("plex_not_found", "Plex server not found", status_code=404)
    parts = url_boundary.parse_url(path)
    safe_path = plex_service._safe_upstream_path(path)
    if (
        parts is None
        or parts.scheme
        or parts.raw_netloc
        or parts.query
        or parts.fragment
        or not safe_path
        or not _CUSTOM_PLEX_ARTWORK_PATH_RE.fullmatch(safe_path)
    ):
        raise PlexError("plex_invalid_reference", "Invalid artwork path", status_code=400)
    client = _custom_plex_client(server)
    try:
        artwork = client.get_bytes(
            safe_path, query={"width": 1000, "height": 1500, "minSize": 1, "upscale": 0}
        )
    except PlexError as exc:
        if exc.status_code == 404:
            raise
        raise PlexError(
            "browse_artwork_unavailable", "Media artwork is unavailable", status_code=502
        ) from None
    media_type = str(artwork.content_type or "").partition(";")[0].strip().lower()
    if (
        not artwork.body
        or len(artwork.body) > MAX_BINARY_RESPONSE_BYTES
        or media_type not in SAFE_IMAGE_TYPES
    ):
        raise PlexError(
            "browse_artwork_unavailable", "Media artwork is unavailable", status_code=502
        )
    return PlexBinaryResponse(body=artwork.body, content_type=media_type)


CUSTOM_PLEX_TRANSCODE_UNOPENED_TTL_SEC = 300.0
_CUSTOM_PLEX_TRANSCODE_UUID_RE = re.compile(r"[0-9a-fA-F-]{36}")


@dataclass
class _CustomPlexTranscodeEntry:
    server_id: str
    session_id: str
    created_at: float
    opened: bool = False


_CUSTOM_PLEX_TRANSCODE_LOCK = threading.RLock()
_CUSTOM_PLEX_TRANSCODE_SESSIONS: dict[tuple[str, str], _CustomPlexTranscodeEntry] = {}


def _sweep_unopened_custom_plex_transcodes_locked(now: float) -> list[tuple[str, str]]:
    stale = [
        key
        for key, entry in _CUSTOM_PLEX_TRANSCODE_SESSIONS.items()
        if not entry.opened and (now - entry.created_at) > CUSTOM_PLEX_TRANSCODE_UNOPENED_TTL_SEC
    ]
    for key in stale:
        _CUSTOM_PLEX_TRANSCODE_SESSIONS.pop(key, None)
    return stale


def _stop_custom_plex_transcode_session(server_id: str, session_id: str) -> bool:
    sid = str(server_id or "").strip()
    clean_sess = str(session_id or "").strip()
    if not sid or not clean_sess:
        return False
    with _CUSTOM_PLEX_TRANSCODE_LOCK:
        entry = _CUSTOM_PLEX_TRANSCODE_SESSIONS.pop((sid, clean_sess), None)
    if entry is None:
        return False
    server = _find_server_by_id(sid)
    if not server or str(server.get("type") or "").strip().lower() != "plex":
        return True
    try:
        client = _custom_plex_client(server)
        client.request_no_content(
            "GET",
            plex_service.TRANSCODE_STOP_PATH,
            query={"session": clean_sess},
        )
    except Exception:
        pass
    return True


def stop_custom_plex_transcode_stream(value: object) -> bool:
    raw = str(value or "").strip()
    if not raw:
        return False
    parsed = _urlparse.urlsplit(raw)
    if not parsed.path.startswith("/browse/stream/"):
        return False
    sid = _urlparse.unquote(parsed.path[len("/browse/stream/") :].split("/", 1)[0]).strip()
    if not sid:
        return False
    outer_q = _urlparse.parse_qs(parsed.query, keep_blank_values=True)
    inner_path = str((outer_q.get("path") or [""])[0] or "").strip()
    if not inner_path:
        return False
    inner_parts = _urlparse.urlsplit(inner_path)
    if inner_parts.path != plex_service.TRANSCODE_START_PATH:
        return False
    inner_q = _urlparse.parse_qs(inner_parts.query, keep_blank_values=True)
    session_id = str((inner_q.get("session") or [""])[0] or "").strip()
    if not session_id:
        return False
    return _stop_custom_plex_transcode_session(sid, session_id)


def stop_all_custom_plex_transcodes() -> int:
    with _CUSTOM_PLEX_TRANSCODE_LOCK:
        entries = list(_CUSTOM_PLEX_TRANSCODE_SESSIONS.values())
        _CUSTOM_PLEX_TRANSCODE_SESSIONS.clear()
    for entry in entries:
        server = _find_server_by_id(entry.server_id)
        if not server or str(server.get("type") or "").strip().lower() != "plex":
            continue
        try:
            _custom_plex_client(server).request_no_content(
                "GET",
                plex_service.TRANSCODE_STOP_PATH,
                query={"session": entry.session_id},
            )
        except Exception:
            pass
    return len(entries)


def open_custom_plex_stream(
    server_id: str,
    path: str,
    *,
    range_header: str = "",
    exp: int | str | None = None,
    sig: str = "",
) -> PlexStreamResponse:
    server = _find_server_by_id(server_id)
    if not server or str(server.get("type") or "").lower() != "plex":
        raise PlexError("plex_not_found", "Plex server not found", status_code=404)
    sid = str(server.get("id") or server_id).strip()
    parts = url_boundary.parse_url(path)
    safe_path = plex_service._safe_upstream_path(path)
    is_direct_part = bool(
        safe_path
        and parts is not None
        and not parts.query
        and safe_path.startswith("/library/parts/")
    )
    is_transcode_stream = bool(
        safe_path
        and parts is not None
        and bool(parts.query)
        and parts.path == plex_service.TRANSCODE_START_PATH
    )
    if (
        parts is None
        or parts.scheme
        or parts.raw_netloc
        or parts.fragment
        or not safe_path
        or not (is_direct_part or is_transcode_stream)
    ):
        raise PlexError("plex_invalid_reference", "Invalid stream path", status_code=400)
    exp_int = _safe_int(exp)
    sig_clean = str(sig or "").strip()
    if exp_int is None or not sig_clean:
        raise PlexError(
            "plex_stream_forbidden", "Missing or invalid stream signature", status_code=403
        )
    if exp_int < int(time.time()):
        raise PlexError(
            "plex_stream_expired", "Stream capability token has expired", status_code=403
        )
    expected_sig = _custom_plex_stream_signature(server, safe_path, exp_int)
    if not hmac.compare_digest(sig_clean, expected_sig):
        raise PlexError("plex_stream_forbidden", "Invalid stream signature", status_code=403)
    client = _custom_plex_client(server)
    if is_transcode_stream:
        transcode_query = dict(_urlparse.parse_qsl(parts.query, keep_blank_values=True))
        session_id = str(transcode_query.get("session") or "").strip()
        if not _CUSTOM_PLEX_TRANSCODE_UUID_RE.fullmatch(session_id):
            raise PlexError("plex_invalid_reference", "Invalid transcode session", status_code=400)
        with _CUSTOM_PLEX_TRANSCODE_LOCK:
            key = (sid, session_id)
            registered = _CUSTOM_PLEX_TRANSCODE_SESSIONS.get(key)
            if registered is None:
                raise PlexError(
                    "plex_stream_expired",
                    "The Plex transcoded stream has expired",
                    status_code=404,
                )
            if registered.opened:
                raise PlexError(
                    "plex_stream_expired",
                    "The Plex transcoded stream has already been opened",
                    status_code=404,
                )
            registered.opened = True
        try:
            return client.open_stream(
                parts.path,
                query=transcode_query,
                on_close=lambda: _stop_custom_plex_transcode_session(sid, session_id),
                allow_incomplete_read=True,
            )
        except Exception:
            _stop_custom_plex_transcode_session(sid, session_id)
            raise
    return client.open_stream(safe_path, range_header=range_header)
