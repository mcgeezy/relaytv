# SPDX-License-Identifier: GPL-3.0-only
"""Leaf-level provider capability registry and media URL classification.

Centralizes scheme sets, provider domain matching (always dot-bounded via
``url_boundary``), opaque catalog sentinels, signed stream detection, and live
broadcast semantics so ``resolver``, ``player``, ``public_media``, ``state``,
and ``peers`` share one source of truth without cross-importing each other.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re
from typing import Literal
from urllib.parse import parse_qs, quote, unquote

from . import url_boundary


LiveKind = Literal["none", "url_or_metadata", "continuous_feed"]
PeerTransferPolicy = Literal["url", "credential_gated_url", "forbidden"]

MEDIA_URL_SCHEMES: tuple[str, ...] = ("http", "https", "rtsp", "rtsps")
HTTP_MEDIA_URL_SCHEMES: tuple[str, ...] = ("http", "https")
RTSP_URL_SCHEMES: tuple[str, ...] = ("rtsp", "rtsps")

USER_MEDIA_SCHEME_PREFIXES: tuple[str, ...] = tuple(
    f"{scheme}://" for scheme in MEDIA_URL_SCHEMES
)
RTSP_SCHEME_PREFIXES: tuple[str, ...] = tuple(
    f"{scheme}://" for scheme in RTSP_URL_SCHEMES
)

IPTV_SENTINEL_HOST = "iptv.invalid"
PLEX_SENTINEL_HOST = "plex.invalid"
JELLYFIN_SENTINEL_HOST = "jellyfin.invalid"
PLEX_SENTINEL_URL = f"https://{PLEX_SENTINEL_HOST}/item"
JELLYFIN_SENTINEL_URL = f"https://{JELLYFIN_SENTINEL_HOST}/item"

_UPLOAD_URL_PREFIX = "/media/uploads/"

# Separate from PROVIDER_SPECS["youtube"].domains on purpose: youtubekids.com
# classifies as provider "youtube", while is_youtube_url historically matched
# standard YouTube watch/short/embed/live hosts only.
_YOUTUBE_VIDEO_DOMAINS: tuple[str, ...] = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
)
_YOUTUBE_WATCH_HOST_DOMAINS: tuple[str, ...] = (
    "youtube.com",
    "youtube-nocookie.com",
)

_SIGNED_DIRECT_QUERY_MARKERS: tuple[str, ...] = (
    "sig",
    "signature",
    "x-signature",
    "expires",
    "expire",
    "x-expires",
    "token",
    "auth",
)

_TWITCH_NON_CHANNEL_ROOTS: frozenset[str] = frozenset(
    {
        "directory",
        "downloads",
        "jobs",
        "p",
        "settings",
        "subscriptions",
        "wallet",
    }
)

_NON_LIVE_STATUSES: frozenset[str] = frozenset(
    {"was_live", "not_live", "post_live", "is_upcoming"}
)
_ACTIVE_LIVE_STATUSES: frozenset[str] = frozenset({"is_live", "live"})
_EXPLICIT_LIVE_ITEM_KEYS: tuple[str, ...] = (
    "is_live",
    "live",
    "live_stream",
    "is_live_stream",
    "livestream",
    "stream_live",
)
_STREAM_MODE_LIVE_HINT_KEYS: tuple[str, ...] = (
    "jellyfin_stream_mode",
    "jellyfin_stream_reason",
    "stream_mode",
    "stream_reason",
)


@dataclass(frozen=True)
class ProviderSpec:
    """Static capability and classification metadata for a media provider."""

    name: str
    display_name: str
    domains: tuple[str, ...] = ()
    cdn_stream_domains: tuple[str, ...] = ()
    uses_ytdlp: bool = False
    default_queue_prefetch: bool = False
    force_stream_resolve: bool = False
    supports_mpv_up_next: bool = True
    live_kind: LiveKind = "none"
    allows_start_pos: bool = True
    peer_transfer_policy: PeerTransferPolicy = "url"


@dataclass(frozen=True)
class LiveSemantics:
    """Resolved live-playback and natural-completion semantics for a media item."""

    is_live: bool
    is_completable_broadcast: bool


# Order of domain-bearing specs is significant: the first matching entry wins,
# preserving the historical provider classification precedence.
_PROVIDER_SPEC_LIST: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        name="youtube",
        display_name="YouTube",
        domains=("youtube.com", "youtu.be", "youtube-nocookie.com", "youtubekids.com"),
        cdn_stream_domains=("googlevideo.com",),
        uses_ytdlp=True,
        default_queue_prefetch=True,
        force_stream_resolve=False,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="rumble",
        display_name="Rumble",
        domains=("rumble.com",),
        cdn_stream_domains=(),
        uses_ytdlp=True,
        default_queue_prefetch=True,
        force_stream_resolve=True,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="twitch",
        display_name="Twitch",
        domains=("twitch.tv",),
        cdn_stream_domains=(),
        uses_ytdlp=True,
        default_queue_prefetch=True,
        force_stream_resolve=False,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="tiktok",
        display_name="TikTok",
        domains=("tiktok.com",),
        cdn_stream_domains=(
            "tiktokcdn.com",
            "tiktokcdn-us.com",
            "tiktokcdn-eu.com",
            "byteoversea.com",
            "byteimg.com",
            "ibyteimg.com",
            "ibytedtos.com",
            "tiktokv.com",
            "tiktokv.us",
            "tiktokv.eu",
            "muscdn.com",
        ),
        uses_ytdlp=True,
        default_queue_prefetch=True,
        force_stream_resolve=False,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="bitchute",
        display_name="BitChute",
        domains=("bitchute.com",),
        cdn_stream_domains=(),
        uses_ytdlp=True,
        default_queue_prefetch=True,
        force_stream_resolve=True,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="odysee",
        display_name="Odysee",
        domains=("odysee.com", "lbry.tv"),
        cdn_stream_domains=(),
        uses_ytdlp=True,
        default_queue_prefetch=True,
        force_stream_resolve=False,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="vimeo",
        display_name="Vimeo",
        domains=("vimeo.com",),
        cdn_stream_domains=(),
        uses_ytdlp=True,
        default_queue_prefetch=True,
        force_stream_resolve=False,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="rtsp",
        display_name="RTSP",
        domains=(),
        cdn_stream_domains=(),
        uses_ytdlp=False,
        default_queue_prefetch=False,
        force_stream_resolve=False,
        supports_mpv_up_next=False,
        live_kind="continuous_feed",
        allows_start_pos=False,
        peer_transfer_policy="credential_gated_url",
    ),
    ProviderSpec(
        name="iptv",
        display_name="IPTV",
        domains=(),
        cdn_stream_domains=(),
        uses_ytdlp=False,
        default_queue_prefetch=False,
        force_stream_resolve=False,
        supports_mpv_up_next=False,
        live_kind="continuous_feed",
        allows_start_pos=False,
        peer_transfer_policy="forbidden",
    ),
    ProviderSpec(
        name="jellyfin",
        display_name="Jellyfin",
        domains=(),
        cdn_stream_domains=(),
        uses_ytdlp=False,
        default_queue_prefetch=False,
        force_stream_resolve=False,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="emby",
        display_name="Emby",
        domains=(),
        cdn_stream_domains=(),
        uses_ytdlp=False,
        default_queue_prefetch=False,
        force_stream_resolve=False,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="plex",
        display_name="Plex",
        domains=(),
        cdn_stream_domains=(),
        uses_ytdlp=False,
        default_queue_prefetch=False,
        force_stream_resolve=False,
        supports_mpv_up_next=False,
        live_kind="none",
        allows_start_pos=True,
        peer_transfer_policy="forbidden",
    ),
    ProviderSpec(
        name="upload",
        display_name="Upload",
        domains=(),
        cdn_stream_domains=(),
        uses_ytdlp=False,
        default_queue_prefetch=False,
        force_stream_resolve=False,
        supports_mpv_up_next=True,
        live_kind="none",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
    ProviderSpec(
        name="other",
        display_name="Other",
        domains=(),
        cdn_stream_domains=(),
        uses_ytdlp=True,
        default_queue_prefetch=False,
        force_stream_resolve=False,
        supports_mpv_up_next=True,
        live_kind="url_or_metadata",
        allows_start_pos=True,
        peer_transfer_policy="url",
    ),
)

PROVIDER_SPECS: dict[str, ProviderSpec] = {spec.name: spec for spec in _PROVIDER_SPEC_LIST}

_DEFAULT_QUEUE_PREFETCH_PROVIDERS: frozenset[str] = frozenset(
    spec.name for spec in _PROVIDER_SPEC_LIST if spec.default_queue_prefetch
)
_DEFAULT_FORCE_RESOLVE_PROVIDERS: frozenset[str] = frozenset(
    spec.name for spec in _PROVIDER_SPEC_LIST if spec.force_stream_resolve
)


def get_provider_spec(provider: object) -> ProviderSpec:
    """Return the ``ProviderSpec`` for ``provider``, defaulting to ``other``."""
    norm = str(provider or "").strip().lower()
    return PROVIDER_SPECS.get(norm, PROVIDER_SPECS["other"])


def provider_display_name(provider: object, *, jellyfin_server_type: object = "") -> str:
    """Return the human-facing provider brand label."""
    prov = str(provider or "").strip().lower()
    if not prov:
        return "Video"
    if prov == "jellyfin" and str(jellyfin_server_type or "").strip().lower() == "emby":
        return PROVIDER_SPECS["emby"].display_name
    spec = PROVIDER_SPECS.get(prov)
    if spec is not None:
        return spec.display_name
    return prov.title()


def default_queue_prefetch_providers() -> frozenset[str]:
    """Return providers whose streams are prefetched by default when queued."""
    return _DEFAULT_QUEUE_PREFETCH_PROVIDERS


def default_force_resolve_providers() -> frozenset[str]:
    """Return providers forced through server-side resolution by default."""
    return _DEFAULT_FORCE_RESOLVE_PROVIDERS


def provider_supports_mpv_up_next(provider: object) -> bool:
    """Return whether ``provider`` can be armed in mpv's internal up-next playlist."""
    return get_provider_spec(provider).supports_mpv_up_next


def provider_allows_start_pos(provider: object) -> bool:
    """Return whether ``provider`` supports resume/seek startup offsets."""
    return get_provider_spec(provider).allows_start_pos


def provider_peer_transfer_policy(provider: object) -> PeerTransferPolicy:
    """Return how ``provider`` items are treated during peer device transfer."""
    return get_provider_spec(provider).peer_transfer_policy


def url_hostname(url: object) -> str:
    """Return the lowercased hostname, or ``""`` when ``url`` is malformed."""
    parsed = url_boundary.parse_url(url)
    return parsed.hostname if parsed is not None else ""


def http_url_origin_tuple(url: object) -> tuple[str, str, int] | None:
    """Return ``(scheme, hostname, effective_port)`` for an http(s) URL, or ``None``."""
    parsed = url_boundary.parse_url(url)
    if parsed is None or parsed.scheme not in HTTP_MEDIA_URL_SCHEMES or not parsed.hostname:
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    return (parsed.scheme, parsed.hostname, int(parsed.port or default_port))


def same_http_origin(left: object, right: object) -> bool:
    """Return True when ``left`` and ``right`` share an identical http(s) origin."""
    lo = http_url_origin_tuple(left)
    ro = http_url_origin_tuple(right)
    return bool(lo is not None and ro is not None and lo == ro)


def is_rtsp_url(url: object) -> bool:
    """Return True when ``url`` parses with an ``rtsp`` or ``rtsps`` scheme."""
    parsed = url_boundary.parse_url(url)
    return bool(parsed is not None and parsed.scheme in RTSP_URL_SCHEMES)


def is_youtube_url(url: object) -> bool:
    """Return True when ``url`` is an http(s) YouTube watch/short/embed/live URL."""
    parsed = url_boundary.parse_url(url)
    if parsed is None or parsed.scheme not in HTTP_MEDIA_URL_SCHEMES or not parsed.hostname:
        return False
    return url_boundary.host_matches_any(parsed.hostname, _YOUTUBE_VIDEO_DOMAINS)


_YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}\Z")


def _clean_youtube_video_id(candidate: object) -> str | None:
    vid = str(candidate or "")
    if not _YOUTUBE_VIDEO_ID_RE.fullmatch(vid):
        return None
    return vid


def youtube_id_from_url(url: object) -> str | None:
    """Extract a validated 11-character YouTube video ID from common YouTube URL shapes."""
    parsed = url_boundary.parse_url(url)
    if parsed is None or parsed.scheme not in HTTP_MEDIA_URL_SCHEMES or not parsed.hostname:
        return None
    host = parsed.hostname
    path = parsed.path

    if url_boundary.host_matches(host, "youtu.be"):
        vid = path.strip("/").split("/")[0]
        return _clean_youtube_video_id(vid)

    if url_boundary.host_matches_any(host, _YOUTUBE_WATCH_HOST_DOMAINS):
        try:
            q = parse_qs(parsed.query)
        except Exception:
            q = {}
        if "v" in q and q["v"]:
            return _clean_youtube_video_id(q["v"][0])
        for prefix in ("/shorts/", "/embed/", "/live/"):
            if path.startswith(prefix):
                parts = path.split("/")
                if len(parts) >= 3:
                    return _clean_youtube_video_id(parts[2])
    return None


def is_sentinel_media_url(url: object) -> str | None:
    """Return the owning provider for opaque ``*.invalid`` sentinel URLs, or ``None``."""
    parsed = url_boundary.parse_url(url)
    if parsed is None or parsed.scheme not in HTTP_MEDIA_URL_SCHEMES:
        return None
    if parsed.hostname == IPTV_SENTINEL_HOST:
        return "iptv"
    if parsed.hostname == PLEX_SENTINEL_HOST:
        return "plex"
    if parsed.hostname == JELLYFIN_SENTINEL_HOST:
        return "jellyfin"
    return None


def build_iptv_sentinel_url(source_id: str, channel_id: str) -> str:
    """Build the credential-free persistence sentinel URL for an IPTV channel."""
    sid = str(source_id or "").strip()
    cid = str(channel_id or "").strip()
    if sid and cid:
        return f"https://{IPTV_SENTINEL_HOST}/{sid}/{cid}"
    return f"https://{IPTV_SENTINEL_HOST}/channel"


def build_plex_sentinel_url() -> str:
    """Build the durable placeholder URL for a Plex catalog item."""
    return PLEX_SENTINEL_URL


def build_jellyfin_sentinel_url(
    item_id: object = "",
    *,
    server_id: object = "",
    media_source_id: object = "",
) -> str:
    """Build the credential-free persistence sentinel URL for a Jellyfin/Emby item."""
    iid = str(item_id or "").strip()
    sid = str(server_id or "").strip()
    msid = str(media_source_id or "").strip()
    if not iid:
        return JELLYFIN_SENTINEL_URL
    encoded_iid = quote(iid, safe="")
    if sid and sid.lower() != "item":
        base = f"https://{JELLYFIN_SENTINEL_HOST}/{quote(sid, safe='')}/{encoded_iid}"
    else:
        base = f"{JELLYFIN_SENTINEL_URL}/{encoded_iid}"
    if msid:
        return f"{base}?mediaSourceId={quote(msid, safe='')}"
    return base


def parse_jellyfin_sentinel_url(url: object) -> dict[str, str] | None:
    """Parse a ``jellyfin.invalid`` sentinel URL into ``item_id``, ``server_id``, and ``media_source_id``."""
    if is_sentinel_media_url(url) != "jellyfin":
        return None
    parsed = url_boundary.parse_url(url)
    if parsed is None:
        return None
    segments = [unquote(seg) for seg in parsed.path.split("/") if seg]
    server_id = ""
    item_id = ""
    if len(segments) >= 2:
        first, second = segments[0], segments[1]
        if first.lower() == "item":
            item_id = second
        else:
            server_id = first
            item_id = second
    elif len(segments) == 1 and segments[0].lower() != "item":
        item_id = segments[0]
    media_source_id = ""
    if parsed.query:
        try:
            q = parse_qs(parsed.query)
        except Exception:
            q = {}
        for key, vals in q.items():
            if key.lower() == "mediasourceid" and vals and str(vals[0] or "").strip():
                media_source_id = str(vals[0]).strip()
                break
    return {
        "item_id": item_id.strip(),
        "server_id": server_id.strip(),
        "media_source_id": media_source_id,
    }


def jellyfin_dedupe_scope(item: dict, url: str) -> tuple[str, str]:
    """Identify the server and playable version, including older URL-only entries."""
    server = str(item.get("browse_server_id") or "").strip()
    source = str(item.get("jellyfin_media_source_id") or "").strip()
    sentinel = parse_jellyfin_sentinel_url(url)
    if sentinel:
        server = server or sentinel["server_id"]
        source = source or sentinel["media_source_id"]
    elif parsed := url_boundary.parse_url(url):
        server = server or parsed.raw_netloc.rpartition("@")[2]
        if not source:
            for key, values in parse_qs(parsed.query).items():
                if key.lower() == "mediasourceid" and values:
                    source = values[0].strip()
                    break
    return server.lower(), source.lower()


def _default_is_upload_url(url: object) -> bool:
    parsed = url_boundary.parse_url(url)
    return bool(parsed is not None and parsed.path.startswith(_UPLOAD_URL_PREFIX))


def classify_provider(
    url: object,
    *,
    item: dict | None = None,
    include_cdn_hosts: bool = False,
    is_upload_url_fn: Callable[[object], bool] | None = None,
) -> str:
    """Classify the canonical provider ID for ``url`` and optional ``item`` metadata."""
    if isinstance(item, dict):
        explicit = str(item.get("provider") or "").strip().lower()
        if explicit and explicit != "other":
            return explicit
        if item.get("iptv_source_id") or item.get("iptv_channel_id"):
            return "iptv"
        if item.get("plex_item_id"):
            return "plex"
        browse_stype = str(item.get("browse_server_type") or "").strip().lower()
        if browse_stype in ("jellyfin", "emby"):
            return browse_stype
        if item.get("jellyfin_item_id"):
            return "jellyfin"
        if item.get("upload_id"):
            return "upload"

    target_url: object = url
    if not str(target_url or "").strip() and isinstance(item, dict):
        target_url = item.get("url") or item.get("input") or ""

    upload_check = is_upload_url_fn or _default_is_upload_url
    try:
        if upload_check(target_url):
            return "upload"
    except Exception:
        pass

    sentinel = is_sentinel_media_url(target_url)
    if sentinel is not None:
        return sentinel

    parsed = url_boundary.parse_url(target_url)
    if parsed is None:
        return "other"
    if parsed.scheme in RTSP_URL_SCHEMES:
        return "rtsp"
    host = parsed.hostname
    if not host:
        return "other"

    for spec in _PROVIDER_SPEC_LIST:
        if spec.domains and url_boundary.host_matches_any(host, spec.domains):
            return spec.name

    if include_cdn_hosts:
        for spec in _PROVIDER_SPEC_LIST:
            if spec.cdn_stream_domains and url_boundary.host_matches_any(
                host, spec.cdn_stream_domains
            ):
                return spec.name

    return "other"


def looks_like_signed_direct_stream(url: object) -> bool:
    """Return True when ``url`` looks like a signed direct CDN media stream."""
    parsed = url_boundary.parse_url(url)
    if parsed is None or not parsed.hostname:
        return False
    path = parsed.path.lower()
    if not (
        path.endswith(".mp4")
        or path.endswith(".m3u8")
        or "/stream" in path
        or "/video" in path
    ):
        return False
    try:
        q = parse_qs(parsed.query)
    except Exception:
        return False
    keys = {k.lower() for k in q.keys()}
    return any(k in keys for k in _SIGNED_DIRECT_QUERY_MARKERS)


def has_jellyfin_media_path(url: object) -> bool:
    """Return True when ``url`` is http(s) (or relative) and has ``/Items/<id>`` or ``/Videos/<id>``."""
    parsed = url_boundary.parse_url(url)
    if parsed is None:
        return False
    if parsed.scheme and parsed.scheme not in HTTP_MEDIA_URL_SCHEMES:
        return False
    segs = [seg for seg in parsed.path.split("/") if seg]
    for idx, seg in enumerate(segs):
        if seg.lower() in ("items", "videos") and (idx + 1) < len(segs):
            return bool(segs[idx + 1].strip())
    return False


def item_has_explicit_jellyfin_identity(item: object) -> bool:
    """Return True when ``item`` carries explicit Jellyfin or Emby metadata."""
    if not isinstance(item, dict):
        return False
    if str(item.get("provider") or "").strip().lower() in ("jellyfin", "emby"):
        return True
    if str(item.get("jellyfin_item_id") or "").strip():
        return True
    if str(item.get("browse_server_type") or "").strip().lower() in ("jellyfin", "emby"):
        return True
    return False


def _value_truthy_live(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value) != 0.0
    return str(value or "").strip().lower() in ("1", "true", "yes", "on", "live")


def url_looks_like_live_stream(url: object, provider: str) -> bool:
    """Return True when ``url`` has a live-broadcast URL shape for ``provider``."""
    prov = str(provider or "").strip().lower()
    spec = get_provider_spec(prov)
    if spec.live_kind == "continuous_feed" or is_rtsp_url(url):
        return True
    if spec.live_kind == "none":
        return False

    parsed = url_boundary.parse_url(url)
    if parsed is None:
        return False
    path = parsed.path.strip().lower()
    host = parsed.hostname
    if not path:
        return False

    if prov == "youtube":
        if "/live" in path:
            return True
        try:
            q = parse_qs(parsed.query)
            live_q = str((q.get("live") or [""])[0] or "").strip().lower()
            if live_q in ("1", "true", "yes", "on"):
                return True
        except Exception:
            pass
        return False

    if prov == "twitch":
        if url_boundary.host_matches(host, "clips.twitch.tv"):
            return False
        if (
            path.startswith("/videos/")
            or "/videos/" in path
            or "/clip/" in path
            or path.startswith("/clips/")
        ):
            return False
        segs = [s for s in path.split("/") if s]
        if not segs:
            return False
        if segs[0] in _TWITCH_NON_CHANNEL_ROOTS:
            return False
        return True

    return False


def classify_item_live_semantics(item: object, *, play_url: str = "") -> LiveSemantics:
    """Classify ``(is_live, is_completable_broadcast)`` for ``item``.

    Preserves two distinct invariants required by playback and queue-advance:
    1. Continuous feeds (``iptv``, ``rtsp``) are always ``is_live=True`` and
       ``is_completable_broadcast=False`` so stalls never auto-advance the queue.
    2. Explicit ``is_live=True`` item flags still surface ``is_live=True``, while
       archived/ended ``live_status`` values (``was_live``, ``not_live``,
       ``post_live``, ``is_upcoming``) suppress ``is_completable_broadcast`` and
       prevent ``/live/<id>`` VOD URLs from misclassifying as live broadcasts.
    """
    if not isinstance(item, dict):
        return LiveSemantics(is_live=False, is_completable_broadcast=False)

    effective_url = str(play_url or item.get("url") or "").strip()
    explicit_provider = str(item.get("provider") or "").strip().lower()
    provider = explicit_provider or classify_provider(effective_url, item=item)
    spec = get_provider_spec(provider)

    if spec.live_kind == "continuous_feed":
        return LiveSemantics(is_live=True, is_completable_broadcast=False)

    live_status = str(item.get("live_status") or "").strip().lower()

    is_live = False
    if any(_value_truthy_live(item.get(key)) for key in _EXPLICIT_LIVE_ITEM_KEYS):
        is_live = True
    elif live_status in _NON_LIVE_STATUSES:
        is_live = False
    elif live_status in _ACTIVE_LIVE_STATUSES:
        is_live = True
    elif any("live" in str(item.get(key) or "").strip().lower() for key in _STREAM_MODE_LIVE_HINT_KEYS):
        is_live = True
    elif effective_url:
        is_live = url_looks_like_live_stream(effective_url, provider)

    if live_status in _NON_LIVE_STATUSES:
        is_completable = False
    elif live_status in _ACTIVE_LIVE_STATUSES:
        is_completable = True
    else:
        is_completable = is_live

    return LiveSemantics(is_live=is_live, is_completable_broadcast=is_completable)
