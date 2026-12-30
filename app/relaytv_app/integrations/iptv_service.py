# SPDX-License-Identifier: GPL-3.0-only
"""IPTV product service: source discovery, M3U refresh, catalog, and actions."""

from __future__ import annotations

from functools import lru_cache
import hashlib
import ipaddress
import re
import socket
import threading
import time
import uuid
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from urllib.parse import parse_qsl, urljoin, urlsplit

from fastapi import HTTPException

from .. import playback_service, public_media, url_boundary
from ..config import env_int, env_str, runtime_config
from ..debug import get_logger
from .iptv_store import CatalogPublishRetired, IptvStore, SourceRevisionMismatch


logger = get_logger("iptv")

_ORIG_URLOPEN = urllib.request.urlopen
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")

_STORE_LOCK = threading.Lock()
_STORE: IptvStore | None = None
_STORE_PATH = ""
_REFRESH_LOCKS: dict[str, threading.Lock] = {}
# One stop flag per worker generation. It used to be a module global that
# start_worker cleared, so starting while the previous worker was still
# shutting down un-stopped that worker and left two refresh loops running
# against the same sources.
_WORKER_LOCK = threading.Lock()
_WORKER_STOP: threading.Event | None = None
_WORKER_WAKE: threading.Event | None = None
_WORKER_THREAD: threading.Thread | None = None
_PENDING_REFRESH_SOURCES: set[str] = set()

# Match nonempty lines using the same boundaries as str.splitlines(), without
# materializing a second copy of the playlist.
_M3U_LINE_RE = re.compile(r"[^\n\r\v\f\x1c-\x1e\x85\u2028\u2029]+")
_ATTR_RE = re.compile(r"([A-Za-z0-9_-]+)=(?:\"([^\"]*)\"|'([^']*)'|([^\s,]*))")
_SPLIT_EXTINF_RE = re.compile(r"^((?:[^,\"']++|\"[^\"]*\"|'[^']*')*),(.*)$")
_MAX_CHANNEL_HEADER_CHARS = 512
_HLS_SOURCE_TAGS = ("#EXT-X-TARGETDURATION", "#EXT-X-STREAM-INF", "#EXT-X-MEDIA-SEQUENCE")
# Cap synchronous parse-time DNS lookups so large playlists with thousands of
# unique subdomains cannot stall workers under source_lock; playback, channel
# probes, and connect-time dialing still enforce full DNS validation lazily.
_PARSE_DNS_MAX_LOOKUPS = 64
_PARSE_DNS_TIME_BUDGET_SEC = 2.0


DIRECTORY: tuple[dict[str, object], ...] = (
    {
        "id": "iptv-org-us",
        "name": "iptv-org · United States",
        "provider": "iptv-org",
        "description": "Publicly available channels broadcasting in the United States.",
        "country": "United States",
        "language": "",
        "category": "Country",
        "homepage": "https://github.com/iptv-org/iptv",
        "location": "https://iptv-org.github.io/iptv/countries/us.m3u",
        "provenance": "Community-maintained links to publicly available streams; regional restrictions may apply.",
    },
    {
        "id": "iptv-org-ca",
        "name": "iptv-org · Canada",
        "provider": "iptv-org",
        "description": "Publicly available channels broadcasting in Canada.",
        "country": "Canada",
        "language": "",
        "category": "Country",
        "homepage": "https://github.com/iptv-org/iptv",
        "location": "https://iptv-org.github.io/iptv/countries/ca.m3u",
        "provenance": "Community-maintained links to publicly available streams; regional restrictions may apply.",
    },
    {
        "id": "iptv-org-uk",
        "name": "iptv-org · United Kingdom",
        "provider": "iptv-org",
        "description": "Publicly available channels broadcasting in the United Kingdom.",
        "country": "United Kingdom",
        "language": "",
        "category": "Country",
        "homepage": "https://github.com/iptv-org/iptv",
        "location": "https://iptv-org.github.io/iptv/countries/uk.m3u",
        "provenance": "Community-maintained links to publicly available streams; regional restrictions may apply.",
    },
    {
        "id": "iptv-org-news",
        "name": "iptv-org · News",
        "provider": "iptv-org",
        "description": "Publicly available news channels from multiple countries.",
        "country": "Worldwide",
        "language": "Multiple",
        "category": "News",
        "homepage": "https://github.com/iptv-org/iptv",
        "location": "https://iptv-org.github.io/iptv/categories/news.m3u",
        "provenance": "Community-maintained links to publicly available streams; regional restrictions may apply.",
    },
    {
        "id": "iptv-org-sports",
        "name": "iptv-org · Sports",
        "provider": "iptv-org",
        "description": "Publicly available sports channels from multiple countries.",
        "country": "Worldwide",
        "language": "Multiple",
        "category": "Sports",
        "homepage": "https://github.com/iptv-org/iptv",
        "location": "https://iptv-org.github.io/iptv/categories/sports.m3u",
        "provenance": "Community-maintained links to publicly available streams; regional restrictions may apply.",
    },
    {
        "id": "iptv-org-english",
        "name": "iptv-org · English",
        "provider": "iptv-org",
        "description": "Publicly available English-language channels.",
        "country": "Worldwide",
        "language": "English",
        "category": "Language",
        "homepage": "https://github.com/iptv-org/iptv",
        "location": "https://iptv-org.github.io/iptv/languages/eng.m3u",
        "provenance": "Community-maintained links to publicly available streams; regional restrictions may apply.",
    },
    {
        "id": "iptv-org-spanish",
        "name": "iptv-org · Spanish",
        "provider": "iptv-org",
        "description": "Publicly available Spanish-language channels.",
        "country": "Worldwide",
        "language": "Spanish",
        "category": "Language",
        "homepage": "https://github.com/iptv-org/iptv",
        "location": "https://iptv-org.github.io/iptv/languages/spa.m3u",
        "provenance": "Community-maintained links to publicly available streams; regional restrictions may apply.",
    },
    {
        "id": "free-tv",
        "name": "Free-TV · Worldwide",
        "provider": "Free-TV/IPTV",
        "description": "A quality-focused playlist of officially free television channels.",
        "country": "Worldwide",
        "language": "Multiple",
        "category": "General",
        "homepage": "https://github.com/Free-TV/IPTV",
        "location": "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8",
        "provenance": "Project policy accepts only channels officially provided for free; regional restrictions may apply.",
    },
)


def enabled() -> bool:
    return runtime_config.snapshot().flag("RELAYTV_IPTV_ENABLED", False)


def _database_path() -> str:
    configured = env_str("RELAYTV_IPTV_DB_PATH", "")
    return configured or "/data/iptv.sqlite3"


def store() -> IptvStore:
    global _STORE, _STORE_PATH
    path = _database_path()
    with _STORE_LOCK:
        if _STORE is None or _STORE_PATH != path:
            _STORE = IptvStore(path)
            _STORE_PATH = path
        return _STORE


def reset_store_for_tests() -> None:
    global _STORE, _STORE_PATH
    with _STORE_LOCK:
        _STORE = None
        _STORE_PATH = ""
    with _WORKER_LOCK:
        _PENDING_REFRESH_SOURCES.clear()


def _schedule_source_refresh(source_id: str) -> bool:
    """Queue an enabled source for an immediate worker refresh."""
    current = store().get_source(source_id)
    if current is None or not bool(current.get("enabled")):
        _unschedule_source_refresh(source_id)
        return False
    with _WORKER_LOCK:
        _PENDING_REFRESH_SOURCES.add(source_id)
        if _WORKER_WAKE is not None and _WORKER_THREAD is not None and _WORKER_THREAD.is_alive():
            _WORKER_WAKE.set()
    return True


def _unschedule_source_refresh(source_id: str) -> None:
    with _WORKER_LOCK:
        _PENDING_REFRESH_SOURCES.discard(source_id)


def status() -> dict[str, object]:
    sources = store().status_sources()
    return {
        "enabled": enabled(),
        "source_count": len(sources),
        "channel_count": sum(int(source.get("channel_count") or 0) for source in sources),
        "sources": sources,
    }


def directory(query: str = "") -> list[dict[str, object]]:
    needle = str(query or "").strip().casefold()
    out: list[dict[str, object]] = []
    for preset in DIRECTORY:
        public = {key: value for key, value in preset.items() if key != "location"}
        if needle:
            haystack = " ".join(str(value or "") for value in public.values()).casefold()
            if needle not in haystack:
                continue
        out.append(public)
    return out


def _preset(preset_id: str) -> dict[str, object] | None:
    key = str(preset_id or "").strip()
    return next((dict(item) for item in DIRECTORY if item["id"] == key), None)


def _validate_http_url(value: str, *, field: str) -> str:
    text = str(value or "").strip()
    parsed = url_boundary.parse_url(text)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(status_code=400, detail=f"{field} must be an HTTP or HTTPS URL")
    if url_boundary.is_forbidden_ip_literal(
        parsed.hostname
    ) or url_boundary.has_forbidden_resolved_address(parsed.hostname):
        raise HTTPException(status_code=400, detail=f"{field} targets a forbidden address")
    return text


def create_source(
    *,
    name: str,
    location: str = "",
    content: str = "",
    preset_id: str = "",
    refresh_interval_sec: int = 21600,
) -> dict[str, object]:
    preset = _preset(preset_id) if preset_id else None
    if preset_id and preset is None:
        raise HTTPException(status_code=404, detail="IPTV directory preset not found")
    if preset is not None:
        location = str(preset["location"])
        name = str(name or preset["name"])
    clean_name = str(name or "").strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="source name is required")
    clean_name = clean_name[:120]
    clean_content = str(content or "")
    if clean_content:
        kind = "upload"
        location = ""
        max_bytes = env_int("RELAYTV_IPTV_MAX_PLAYLIST_BYTES", 20 * 1024 * 1024, minimum=1024)
        if len(clean_content.encode("utf-8")) > max_bytes:
            raise HTTPException(
                status_code=413, detail="IPTV playlist exceeds configured size limit"
            )
    else:
        kind = "url"
        location = _validate_http_url(location, field="playlist URL")
    interval = max(300, min(int(refresh_interval_sec or 21600), 7 * 24 * 3600))
    return store().create_source(
        source_id=str(uuid.uuid4()),
        name=clean_name,
        kind=kind,
        location=location,
        content=clean_content,
        preset_id=str(preset_id or ""),
        refresh_interval_sec=interval,
    )


def add_directory_source(preset_id: str) -> dict[str, object]:
    preset = _preset(preset_id)
    if preset is None:
        raise HTTPException(status_code=404, detail="IPTV directory preset not found")
    return create_source(name=str(preset["name"]), preset_id=preset_id)


def update_source(source_id: str, patch: dict[str, object]) -> dict[str, object]:
    cleaned: dict[str, object] = {}
    needs_refresh = False
    if "name" in patch:
        name = str(patch.get("name") or "").strip()[:120]
        if not name:
            raise HTTPException(status_code=400, detail="source name is required")
        cleaned["name"] = name
    if "enabled" in patch:
        cleaned["enabled"] = 1 if bool(patch.get("enabled")) else 0
    if "location" in patch and str(patch.get("location") or "").strip():
        cleaned["location"] = _validate_http_url(
            str(patch.get("location") or ""), field="playlist URL"
        )
        # Point the source at the URL: clear any pasted content, flip a
        # previously uploaded source to URL mode, drop stale conditional
        # validators so the new URL is fully fetched instead of 304-skipped,
        # and reset attempt/error state so the new URL is immediately due.
        cleaned["content"] = ""
        cleaned["kind"] = "url"
        cleaned["etag"] = ""
        cleaned["last_modified"] = ""
        cleaned["last_attempt_at"] = None
        cleaned["last_error"] = ""
        needs_refresh = True
    if "refresh_interval_sec" in patch:
        cleaned["refresh_interval_sec"] = max(
            300, min(int(patch.get("refresh_interval_sec") or 21600), 7 * 24 * 3600)
        )
    updated = store().update_source(source_id, cleaned)
    if updated is None:
        raise HTTPException(status_code=404, detail="IPTV source not found")
    if not bool(updated.get("enabled")):
        _unschedule_source_refresh(source_id)
    elif needs_refresh or ("enabled" in cleaned and updated.get("last_attempt_at") is None):
        _schedule_source_refresh(source_id)
    return updated


def delete_source(source_id: str) -> None:
    if not store().delete_source(source_id):
        raise HTTPException(status_code=404, detail="IPTV source not found")
    _unschedule_source_refresh(source_id)


def _safe_header_value(value: object) -> str:
    """Reduce a playlist-supplied header to what an HTTP client can send.

    ``http.client`` raises on control characters and on anything outside
    Latin-1, so one odd line would leave its channel permanently unplayable.
    """
    text = "".join(
        ch for ch in str(value or "") if " " <= ch <= "\xff" and not "\x7f" <= ch <= "\x9f"
    )
    return text.strip()[:_MAX_CHANNEL_HEADER_CHARS].strip()


def _public_logo_url(raw: str) -> str:
    """Drop signing tokens from a logo URL, leaving any other URL as written.

    Sanitizing also re-encodes the query, which some image hosts reject, so the
    result is used only when something was actually removed.
    """
    cleaned = public_media.sanitize_public_url(raw)
    before, after = urlsplit(raw), urlsplit(cleaned)
    unchanged = (
        not before.fragment
        and before.path == after.path
        and parse_qsl(before.query, keep_blank_values=True)
        == parse_qsl(after.query, keep_blank_values=True)
    )
    return raw if unchanged else cleaned


def _split_extinf(text: str) -> tuple[str, str]:
    m = _SPLIT_EXTINF_RE.match(text)
    if m:
        return m.group(1), m.group(2).strip()
    return text, ""


def parse_m3u(text: str, *, base_url: str = "") -> list[dict[str, object]]:
    body = str(text or "").lstrip("\ufeff")
    if not re.match(r"\s*#EXTM3U", body):
        raise ValueError("playlist is not extended M3U")
    has_catalog_entries = False

    max_entries = env_int("RELAYTV_IPTV_MAX_CHANNELS", 100000, minimum=1, maximum=500000)
    entries: list[dict[str, object]] = []
    pending: dict[str, object] | None = None

    attr_re_findall = _ATTR_RE.findall
    resolved_forbidden_cache: dict[str, bool] = {}
    dns_lookups = 0
    dns_elapsed_sec = 0.0
    dns_budget_exhausted = False
    dns_max_lookups = max(0, int(_PARSE_DNS_MAX_LOOKUPS))
    dns_time_budget = max(0.0, float(_PARSE_DNS_TIME_BUDGET_SEC))

    # Keep decisions local to this playlist. Playback and probes must still
    # revalidate against fresh DNS, even for previously accepted channels.
    @lru_cache(maxsize=512)
    def _forbidden_host(hostname: str) -> bool:
        nonlocal dns_lookups, dns_elapsed_sec, dns_budget_exhausted
        if url_boundary.is_forbidden_ip_literal(hostname):
            return True
        key = hostname.strip().lower().rstrip(".")
        cached = resolved_forbidden_cache.get(key)
        if cached is not None:
            return cached
        # Valid IP literals already passed is_forbidden_ip_literal() above and
        # require no DNS resolution; avoid consuming parse-time DNS budget.
        ip_candidate = key[1:-1] if key.startswith("[") and key.endswith("]") else key
        try:
            ipaddress.ip_address(ip_candidate.split("%", 1)[0])
            return False
        except ValueError:
            pass
        if dns_budget_exhausted or dns_lookups >= dns_max_lookups or dns_elapsed_sec >= dns_time_budget:
            if not dns_budget_exhausted:
                dns_budget_exhausted = True
                logger.debug(
                    "iptv_parse_dns_budget_reached lookups=%d elapsed_sec=%.3f",
                    dns_lookups,
                    dns_elapsed_sec,
                )
            return False
        started = time.monotonic()
        verdict = bool(url_boundary.has_forbidden_resolved_address(hostname))
        dns_elapsed_sec += max(0.0, time.monotonic() - started)
        dns_lookups += 1
        resolved_forbidden_cache[key] = verdict
        return verdict

    @lru_cache(maxsize=256)
    def _safe_logo(raw: str) -> str:
        parsed = url_boundary.parse_url(raw)
        if (
            parsed is None
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or _forbidden_host(parsed.hostname)
        ):
            return ""
        return _public_logo_url(raw)

    # Share repeated strings without retaining unbounded, provider-supplied names.
    @lru_cache(maxsize=512)
    def _shared_group(group: str) -> str:
        return group

    for match in _M3U_LINE_RE.finditer(body):
        line = match.group().strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            has_catalog_entries = True
            info = line.partition(":")[2]
            attrs_text, title = _split_extinf(info)
            attrs = {
                k.lower(): (v1 or v2 or v3).strip() for k, v1, v2, v3 in attr_re_findall(attrs_text)
            }
            raw_logo = attrs.get("tvg-logo", "")
            group = attrs.get("group-title", "")
            pending = {
                "name": title or attrs.get("tvg-name") or "Untitled channel",
                "tvg_id": attrs.get("tvg-id", ""),
                "tvg_name": attrs.get("tvg-name", ""),
                "logo_url": _safe_logo(raw_logo) if raw_logo else "",
                "group_title": _shared_group(group),
                "user_agent": "",
                "referrer": "",
            }
            continue
        if pending is None:
            continue
        if line.startswith("#EXTGRP:"):
            pending["group_title"] = _shared_group(line.split(":", 1)[1].strip())
            continue
        if line.startswith("#EXTVLCOPT:") or line.startswith("#KODIPROP:"):
            option = line.split(":", 1)[1]
            key, _, value = option.partition("=")
            normalized = key.strip().lower()
            if normalized in {"http-user-agent", "user-agent"}:
                pending["user_agent"] = _safe_header_value(value)
            elif normalized in {"http-referrer", "http-referer", "referrer", "referer"}:
                pending["referrer"] = _safe_header_value(value)
            continue
        if line.startswith("#"):
            continue
        stream_url = urljoin(base_url, line) if base_url else line
        parsed = url_boundary.parse_url(stream_url)
        if (
            parsed is None
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or _forbidden_host(parsed.hostname)
        ):
            pending = None
            continue
        pending["stream_url"] = stream_url
        pending["upstream_index"] = len(entries)
        entries.append(pending)
        pending = None
        if len(entries) > max_entries:
            raise ValueError("playlist exceeds configured channel limit")
    if not has_catalog_entries and any(tag in body for tag in _HLS_SOURCE_TAGS):
        raise ValueError("HLS media/master manifest cannot be used as an IPTV source")
    if not entries:
        raise ValueError("playlist contains no playable HTTP channels")
    return entries


def _normalize_identity(value: object) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _assign_channel_ids(
    source_id: str,
    entries: list[dict[str, object]],
    existing: list[dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    # Repeating a line must not demote an otherwise unique tvg: or name: key.
    unique: dict[tuple[str, str, str], dict[str, object]] = {}
    for entry in entries:
        tvg = _normalize_identity(entry.get("tvg_id"))
        name_key = (
            f"{_normalize_identity(entry.get('tvg_name') or entry.get('name'))}|"
            f"{_normalize_identity(entry.get('group_title'))}"
        )
        url = str(entry.get("stream_url") or "").strip()
        unique.setdefault((tvg, name_key, url), entry)
    tvg_counts = Counter(tvg for tvg, _, _ in unique)
    name_counts = Counter(name for _, name, _ in unique)
    # Reconcile against stored identities so a tvg-id duplicate appearing or
    # disappearing across refreshes does not detach a channel's user state.
    # incumbent_tvg: name_key that currently owns each tvg: identity.
    # incumbent_name: name_keys that currently own a name: identity.
    incumbent_tvg: dict[str, str] = {}
    incumbent_name: set[str] = set()
    incumbent_url: set[str] = set()
    for row in existing or []:
        ik = str(row.get("identity_key") or "")
        if ik.startswith("tvg:"):
            nk = (
                f"{_normalize_identity(row.get('tvg_name') or row.get('name'))}|"
                f"{_normalize_identity(row.get('group_title'))}"
            )
            incumbent_tvg.setdefault(ik[len("tvg:") :], nk)
        elif ik.startswith("name:"):
            incumbent_name.add(ik[len("name:") :])
        elif ik.startswith("url:"):
            incumbent_url.add(ik)
    out: list[dict[str, object]] = []
    for (tvg, name_key, url), entry in unique.items():
        url_key = f"url:{name_key}|{url}"
        if url_key in incumbent_url:
            # Older catalogs counted duplicate lines and fell back to this key.
            identity_key = url_key
        elif tvg and tvg_counts[tvg] == 1:
            if name_key in incumbent_name and name_counts[name_key] == 1:
                # Unique tvg-id now, but a stored channel with the same name
                # already holds a name: identity (its tvg duplicate was removed);
                # keep that identity so membership/favorite/rank are not detached.
                identity_key = f"name:{name_key}"
            else:
                identity_key = f"tvg:{tvg}"
        elif tvg and tvg_counts[tvg] > 1 and incumbent_tvg.get(tvg) == name_key:
            identity_key = f"tvg:{tvg}"
        elif name_key.strip("|") and name_counts[name_key] == 1:
            identity_key = f"name:{name_key}"
        else:
            identity_key = url_key
        digest = hashlib.sha256(f"{source_id}|{identity_key}".encode("utf-8")).hexdigest()[:24]
        item = dict(entry)
        item["identity_key"] = identity_key
        item["channel_id"] = digest
        out.append(item)
    # Collapse entries that resolve to the same channel_id (identical name,
    # group, and stream URL). replace_catalog upserts them into one row, so
    # keeping duplicates would inflate channel_count past the browsable total.
    seen: set[str] = set()
    deduped: list[dict[str, object]] = []
    for item in out:
        cid = str(item.get("channel_id") or "")
        if cid in seen:
            continue
        seen.add(cid)
        deduped.append(item)
    return deduped


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if url_boundary.is_forbidden_ip_literal(str(ip)):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        embedded: list[ipaddress.IPv4Address] = []
        if ip.ipv4_mapped is not None:
            embedded.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            embedded.append(ip.sixtofour)
        if ip.teredo is not None:
            embedded.extend(ip.teredo)
        if (
            ip in _NAT64_WELL_KNOWN
            or ip in _NAT64_LOCAL
            or ip in url_boundary._IPV4_TRANSLATED
        ):
            embedded.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if int(ip) <= 0xFFFFFFFF and not ip.is_loopback and not ip.is_unspecified:
            embedded.append(ipaddress.IPv4Address(int(ip)))
        if any(not _ip_is_public(v4) for v4 in embedded):
            return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
        return False
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    return True


def _fetch_target_host_is_public(host: str, port: int) -> bool:
    if url_boundary.is_forbidden_ip_literal(host):
        return False
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    checked = False
    for info in infos:
        checked = True
        raw_addr = str(info[4][0]).split("%", 1)[0]
        if url_boundary.is_forbidden_ip_literal(raw_addr):
            return False
        try:
            ip = ipaddress.ip_address(raw_addr)
        except ValueError:
            return False
        if not _ip_is_public(ip):
            return False
    return checked


def _assert_fetch_target_allowed(url: str) -> None:
    """SSRF guard: always enforce http(s) and block forbidden/metadata/link-local
    targets; on a token-less (open-LAN) deployment, also require public addresses.
    """
    from ..api_auth import configured_api_token

    parsed = url_boundary.parse_url(url)
    if parsed is None or parsed.scheme not in {"http", "https"}:
        raise ValueError("playlist URL must be http(s)")
    host = parsed.hostname
    if not host:
        raise ValueError("playlist URL has no host")
    if url_boundary.is_forbidden_ip_literal(host) or url_boundary.has_forbidden_resolved_address(
        host
    ):
        raise ValueError("playlist host targets a forbidden address")
    if configured_api_token():
        return
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not _fetch_target_host_is_public(host, port):
        raise ValueError("playlist host is not a permitted public address")


class _PublicOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop so a public URL cannot bounce to a
    private/loopback/link-local host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, str(newurl or ""))
        _assert_fetch_target_allowed(resolved)
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        return url_boundary.strip_cross_origin_redirect_headers(
            req.full_url, resolved, redirected
        )


_PUBLIC_FETCH_OPENER = url_boundary.safe_http_opener(
    _PublicOnlyRedirectHandler(), allow_private=False
)
_PRIVATE_FETCH_OPENER = url_boundary.safe_http_opener(
    _PublicOnlyRedirectHandler(), allow_private=True
)
_FETCH_OPENER = _PUBLIC_FETCH_OPENER
_DEFAULT_FETCH_OPENER = _FETCH_OPENER


def _open_fetch_request(request: urllib.request.Request, *, timeout: float):
    from ..api_auth import configured_api_token

    if _FETCH_OPENER is not _DEFAULT_FETCH_OPENER:
        return _FETCH_OPENER.open(request, timeout=timeout)
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    opener = _PRIVATE_FETCH_OPENER if configured_api_token() else _PUBLIC_FETCH_OPENER
    return opener.open(request, timeout=timeout)


def _fetch_source(source: dict[str, object]) -> tuple[str, str, str, bool, str]:
    if str(source.get("kind") or "") == "upload":
        return str(source.get("content") or ""), "", "", False, ""
    location = str(source.get("location") or "")
    _assert_fetch_target_allowed(location)
    headers = {"User-Agent": "RelayTV/1.0 IPTV catalog"}
    if source.get("etag"):
        headers["If-None-Match"] = str(source["etag"])
    if source.get("last_modified"):
        headers["If-Modified-Since"] = str(source["last_modified"])
    request = urllib.request.Request(location, headers=headers)
    timeout = env_int("RELAYTV_IPTV_FETCH_TIMEOUT_SEC", 15, minimum=2, maximum=120)
    max_bytes = env_int("RELAYTV_IPTV_MAX_PLAYLIST_BYTES", 20 * 1024 * 1024, minimum=1024)
    try:
        with _open_fetch_request(request, timeout=timeout) as response:
            if int(getattr(response, "status", 200) or 200) == 304:
                resp_headers = getattr(response, "headers", None)
                return (
                    "",
                    str(
                        (resp_headers.get("ETag") if resp_headers else None)
                        or source.get("etag")
                        or ""
                    ),
                    str(
                        (resp_headers.get("Last-Modified") if resp_headers else None)
                        or source.get("last_modified")
                        or ""
                    ),
                    True,
                    location,
                )
            payload = response.read(max_bytes + 1)
            if len(payload) > max_bytes:
                raise ValueError("playlist exceeds configured size limit")
            charset = response.headers.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset)
            except (LookupError, UnicodeDecodeError):
                text = payload.decode("utf-8", errors="replace")
            return (
                text,
                str(response.headers.get("ETag") or ""),
                str(response.headers.get("Last-Modified") or ""),
                False,
                str(response.geturl() or location),
            )
    except urllib.error.HTTPError as exc:
        if int(exc.code) == 304:
            err_headers = getattr(exc, "headers", None)
            return (
                "",
                str(
                    (err_headers.get("ETag") if err_headers else None)
                    or source.get("etag")
                    or ""
                ),
                str(
                    (err_headers.get("Last-Modified") if err_headers else None)
                    or source.get("last_modified")
                    or ""
                ),
                True,
                location,
            )
        raise ValueError(f"playlist fetch failed with HTTP {int(exc.code)}") from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"playlist fetch failed ({type(exc).__name__})") from exc


def _retired_refresh(source_id: str) -> dict[str, object]:
    logger.info("iptv_refresh_retired source_id=%s", source_id)
    return {"ok": False, "source_id": source_id, "retired": True}


def refresh_source(
    source_id: str,
    *,
    publish_guard: Callable[[], bool] | None = None,
) -> dict[str, object]:
    source = store().get_source(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="IPTV source not found")
    if not bool(source.get("enabled")):
        raise HTTPException(status_code=409, detail="IPTV source is disabled")
    with _STORE_LOCK:
        source_lock = _REFRESH_LOCKS.setdefault(source_id, threading.Lock())
    if not source_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="IPTV source refresh already running")
    expected_revision: int | None = None
    try:
        source = store().get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="IPTV source not found")
        if not bool(source.get("enabled")):
            raise HTTPException(status_code=409, detail="IPTV source is disabled")
        raw_revision = source.get("config_revision")
        expected_revision = int(raw_revision) if raw_revision is not None else None
        if publish_guard is not None and not publish_guard():
            return _retired_refresh(source_id)
        store().mark_refresh_attempt(
            source_id,
            expected_revision=expected_revision,
            publish_guard=publish_guard,
        )
        text, etag, last_modified, not_modified, final_url = _fetch_source(source)
        if publish_guard is not None and not publish_guard():
            return _retired_refresh(source_id)
        if not_modified:
            store().mark_refresh_not_modified(
                source_id,
                etag=etag,
                last_modified=last_modified,
                expected_revision=expected_revision,
                publish_guard=publish_guard,
            )
            return {"ok": True, "source_id": source_id, "not_modified": True}
        base_url = final_url or str(source.get("location") or "")
        entries = parse_m3u(text, base_url=base_url)
        channels = _assign_channel_ids(source_id, entries, store().channel_identities(source_id))
        result = store().replace_catalog(
            source_id,
            channels,
            etag=etag,
            last_modified=last_modified,
            expected_revision=expected_revision,
            publish_guard=publish_guard,
        )
        return {"ok": True, "source_id": source_id, "not_modified": False, **result}
    except SourceRevisionMismatch:
        pass
    except CatalogPublishRetired:
        return _retired_refresh(source_id)
    except HTTPException:
        raise
    except Exception as exc:
        if publish_guard is not None and not publish_guard():
            return _retired_refresh(source_id)
        if isinstance(exc, ValueError):
            message = str(exc or "invalid IPTV playlist")[:500]
        else:
            message = f"playlist refresh failed ({type(exc).__name__})"
        try:
            store().mark_refresh_error(
                source_id,
                message,
                expected_revision=expected_revision,
                publish_guard=publish_guard,
            )
        except CatalogPublishRetired:
            return _retired_refresh(source_id)
        except SourceRevisionMismatch:
            pass
        else:
            logger.warning(
                "iptv_refresh_failed source_id=%s error_type=%s", source_id, type(exc).__name__
            )
            raise HTTPException(status_code=502, detail=message) from exc
    finally:
        source_lock.release()

    if publish_guard is not None and not publish_guard():
        return _retired_refresh(source_id)
    rescheduled = _schedule_source_refresh(source_id)
    logger.info("iptv_refresh_stale source_id=%s rescheduled=%s", source_id, rescheduled)
    return {
        "ok": False,
        "source_id": source_id,
        "stale": True,
        "rescheduled": rescheduled,
    }


def list_channels(**kwargs) -> dict[str, object]:
    return store().query_channels(**kwargs)


def update_channel(source_id: str, channel_id: str, patch: dict[str, object]) -> dict[str, object]:
    updated = store().update_channel(source_id, channel_id, patch)
    if updated is None:
        raise HTTPException(status_code=404, detail="IPTV channel not found")
    return updated


def set_group_hidden(source_id: str, group: str, hidden: bool) -> int:
    return store().set_group_hidden(source_id, group, hidden)


def reorder_channel(
    source_id: str,
    channel_id: str,
    *,
    before_channel_id: str = "",
    after_channel_id: str = "",
) -> None:
    if bool(before_channel_id) == bool(after_channel_id):
        raise HTTPException(status_code=400, detail="provide exactly one reorder anchor")
    if not store().reorder_channel(
        source_id,
        channel_id,
        before_channel_id=before_channel_id,
        after_channel_id=after_channel_id,
    ):
        raise HTTPException(status_code=404, detail="IPTV channel or reorder anchor not found")


def _playable_item(source_id: str, channel_id: str) -> dict[str, object]:
    channel = store().get_channel(source_id, channel_id)
    if channel is None or not bool(channel.get("active")):
        raise HTTPException(status_code=404, detail="IPTV channel is unavailable")
    stream_url = str(channel.get("stream_url") or "").strip()
    parsed_stream = url_boundary.parse_url(stream_url)
    if (
        parsed_stream is None
        or parsed_stream.scheme not in {"http", "https"}
        or not parsed_stream.hostname
        or url_boundary.is_forbidden_ip_literal(parsed_stream.hostname)
        or url_boundary.has_forbidden_resolved_address(parsed_stream.hostname)
    ):
        raise HTTPException(status_code=400, detail="IPTV channel stream URL is forbidden")
    headers: dict[str, str] = {}
    # Cleaned again on use: rows stored before the parser did this stay in the
    # catalog for as long as the playlist keeps answering 304.
    if user_agent := _safe_header_value(channel.get("user_agent")):
        headers["User-Agent"] = user_agent
    if referrer := _safe_header_value(channel.get("referrer")):
        headers["Referer"] = referrer
    logo_url = str(channel.get("logo_url") or "").strip()
    if logo_url:
        parsed_logo = url_boundary.parse_url(logo_url)
        if (
            parsed_logo is None
            or parsed_logo.scheme not in {"http", "https"}
            or not parsed_logo.hostname
            or parsed_logo.username
            or parsed_logo.password
            or url_boundary.is_forbidden_ip_literal(parsed_logo.hostname)
            or url_boundary.has_forbidden_resolved_address(parsed_logo.hostname)
        ):
            logo_url = ""
    return {
        "provider": "iptv",
        "title": str(channel.get("name") or "IPTV channel"),
        "channel": str(channel.get("group_title") or "IPTV"),
        "thumbnail": logo_url,
        "url": stream_url,
        "iptv_source_id": source_id,
        "iptv_channel_id": channel_id,
        **({"http_headers": headers} if headers else {}),
    }


def resolve_queue_item(item: dict[str, object]) -> dict[str, object]:
    """Resolve a persisted IPTV queue/history reference to its current stream."""
    source_id = str(item.get("iptv_source_id") or "").strip()
    channel_id = str(item.get("iptv_channel_id") or "").strip()
    if not source_id or not channel_id:
        raise HTTPException(status_code=400, detail="invalid IPTV catalog reference")
    resolved = _playable_item(source_id, channel_id)
    for key in ("history_id", "resume_pos"):
        if item.get(key) is not None:
            resolved[key] = item[key]
    return resolved


def channel_action(source_id: str, channel_id: str, command: str) -> dict[str, object]:
    item = _playable_item(source_id, channel_id)
    action = str(command or "play_now").strip().lower()
    try:
        if action == "play_now":
            now = playback_service.play_now(
                item,
                use_resolver=False,
                cec=False,
                clear_queue=False,
                mode="iptv",
            )
            # Launching mpv is not proof the stream plays; leave the recorded
            # availability to real probes (scheduled + the explicit Check action)
            # so a dead or geo-blocked channel keeps its warning.
            return {"ok": True, "action": action, "now_playing": now}
        if action == "play_next":
            qlen, _snapshot = playback_service.queue_item_next(item)
            return {"ok": True, "action": action, "queue_length": qlen}
        if action == "play_last":
            qlen, _snapshot = playback_service.queue_item(item)
            return {"ok": True, "action": action, "queue_length": qlen}
        raise HTTPException(status_code=400, detail="unsupported IPTV channel action")
    except HTTPException:
        raise
    except Exception:
        # Display/runtime startup errors are not proof that a remote channel
        # failed. Availability failures come from bounded channel checks.
        raise


def check_channel(
    source_id: str,
    channel_id: str,
    *,
    publish_guard: Callable[[], bool] | None = None,
) -> dict[str, object]:
    catalog = store()
    channel = catalog.get_channel(source_id, channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="IPTV channel not found")
    url = str(channel.get("stream_url") or "")
    headers = {"User-Agent": _safe_header_value(channel.get("user_agent")) or "RelayTV/1.0"}
    if referrer := _safe_header_value(channel.get("referrer")):
        headers["Referer"] = referrer
    request = urllib.request.Request(url, headers=headers)
    timeout = env_int("RELAYTV_IPTV_PROBE_TIMEOUT_SEC", 8, minimum=2, maximum=30)
    available = False
    try:
        _assert_fetch_target_allowed(url)
        with _open_fetch_request(request, timeout=timeout) as response:
            status_code = int(getattr(response, "status", 200) or 200)
            sample = response.read(64 * 1024)
            available = 200 <= status_code < 400 and bool(sample)
    except Exception:
        available = False
    try:
        updated = catalog.mark_channel_check(
            source_id,
            channel_id,
            available=available,
            expected_stream=(url, channel.get("user_agent", ""), channel.get("referrer", "")),
            publish_guard=publish_guard,
        )
    except CatalogPublishRetired:
        logger.info(
            "iptv_channel_check_retired source_id=%s channel_id=%s",
            source_id,
            channel_id,
        )
        return {"source_id": source_id, "channel_id": channel_id, "retired": True}
    if updated is None:
        # The probe takes seconds; the source or channel was removed meanwhile.
        raise HTTPException(status_code=404, detail="IPTV channel not found")
    return updated


def remove_unavailable(*, source_id: str = "") -> int:
    if source_id and store().get_source(source_id) is None:
        raise HTTPException(status_code=404, detail="IPTV source not found")
    return store().remove_unavailable(source_id=source_id)


def _check_due_favorites(stop: threading.Event | None = None) -> None:
    interval = env_int("RELAYTV_IPTV_CHECK_INTERVAL_SEC", 21600, minimum=300, maximum=604800)
    batch = env_int("RELAYTV_IPTV_CHECK_BATCH", 3, minimum=1, maximum=20)
    due = store().channels_due_for_check(before=time.time() - interval, limit=batch)
    for channel in due:
        if stop is not None and stop.is_set():
            return
        try:
            if stop is None:
                check_channel(str(channel["source_id"]), str(channel["channel_id"]))
            else:
                check_channel(
                    str(channel["source_id"]),
                    str(channel["channel_id"]),
                    publish_guard=lambda stop=stop: not stop.is_set(),
                )
        except Exception:
            pass


def _refresh_due_sources(stop: threading.Event | None = None) -> None:
    if not enabled():
        return
    with _WORKER_LOCK:
        pending = set(_PENDING_REFRESH_SOURCES)
    now = time.time()
    sources = store().list_sources()
    existing_ids = {str(source["id"]) for source in sources}
    stale_pending = pending - existing_ids
    if stale_pending:
        with _WORKER_LOCK:
            _PENDING_REFRESH_SOURCES.difference_update(stale_pending)
    for source in sources:
        if stop is not None and stop.is_set():
            return
        sid = str(source["id"])
        is_pending = sid in pending
        if not bool(source.get("enabled")):
            if is_pending:
                with _WORKER_LOCK:
                    _PENDING_REFRESH_SOURCES.discard(sid)
            continue
        last = float(source.get("last_attempt_at") or 0.0)
        interval = max(300, int(source.get("refresh_interval_sec") or 21600))
        # Deterministic per-source jitter avoids synchronized fetch bursts;
        # a failed source backs off for twice its normal interval.
        jitter = 0.9 + (int(hashlib.sha256(sid.encode()).hexdigest()[:2], 16) / 2550.0)
        interval = int(interval * jitter * (2 if source.get("last_error") else 1))
        if not is_pending and last and (now - last) < interval:
            continue
        if is_pending:
            with _WORKER_LOCK:
                _PENDING_REFRESH_SOURCES.discard(sid)
        try:
            if stop is None:
                refresh_source(sid)
            else:
                refresh_source(
                    sid,
                    publish_guard=lambda stop=stop: not stop.is_set(),
                )
        except HTTPException as exc:
            if is_pending and exc.status_code == 409 and "already running" in str(exc.detail):
                with _WORKER_LOCK:
                    _PENDING_REFRESH_SOURCES.add(sid)
        except Exception:
            pass


def start_worker() -> None:
    global _WORKER_THREAD, _WORKER_STOP, _WORKER_WAKE
    with _WORKER_LOCK:
        if _WORKER_THREAD is not None and _WORKER_THREAD.is_alive():
            return
        stop = threading.Event()
        wake = threading.Event()
        if _PENDING_REFRESH_SOURCES:
            wake.set()

        def _run(stop: threading.Event = stop, wake: threading.Event = wake) -> None:
            # Closes over its own flags, so a later start cannot revive it and a
            # retired generation cannot outlive its stop.
            while not stop.is_set():
                woken = wake.wait(60.0)
                if stop.is_set():
                    break
                if woken:
                    wake.clear()
                    _refresh_due_sources(stop)
                else:
                    _refresh_due_sources(stop)
                    if enabled():
                        _check_due_favorites(stop)

        thread = threading.Thread(target=_run, name="relaytv-iptv-refresh", daemon=True)
        _WORKER_STOP = stop
        _WORKER_WAKE = wake
        _WORKER_THREAD = thread
        thread.start()


def stop_worker(*, timeout: float = 2.0) -> None:
    """Retire the refresh worker and wait, briefly, for it to leave.

    Joining matters at shutdown: a refresh in flight holds source state and
    network handles, and without the join the process could exit or a
    replacement could start while it was still running.
    """
    global _WORKER_THREAD, _WORKER_STOP, _WORKER_WAKE
    with _WORKER_LOCK:
        stop = _WORKER_STOP
        wake = _WORKER_WAKE
        thread = _WORKER_THREAD
        _WORKER_STOP = None
        _WORKER_WAKE = None
        _WORKER_THREAD = None
        if stop is not None:
            stop.set()
        if wake is not None:
            wake.set()
    if thread is not None and thread.is_alive() and timeout > 0:
        thread.join(timeout=timeout)
        if thread.is_alive():
            # A refresh can take longer than the join; it will exit on its own
            # next loop because its flag is set and no longer reachable.
            logger.warning("iptv_refresh_worker_did_not_exit")
