# SPDX-License-Identifier: GPL-3.0-only
"""RelayTV-facing Seerr product behavior and sanitized integration status."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import math
import re
import threading
import time
import urllib.parse

from ..debug import get_logger
from .seerr_client import (
    SeerrBinaryResponse,
    SeerrClient,
    SeerrConfig,
    SeerrError,
)
from . import jellyfin_service, seerr_sessions

logger = get_logger("seerr")

_MEDIA_SERVER_TYPES = {
    1: "plex",
    2: "jellyfin",
    3: "emby",
    4: "not_configured",
}

_MEDIA_STATUSES = {
    1: "unknown",
    2: "pending",
    3: "processing",
    4: "partially_available",
    5: "available",
    6: "blocklisted",
    7: "deleted",
}
_REQUEST_STATUSES = {
    1: "pending",
    2: "approved",
    3: "declined",
    4: "failed",
    5: "completed",
}
_DISCOVER_PATHS = {
    "trending": "/discover/trending",
    "movies": "/discover/movies",
    "tv": "/discover/tv",
}
_REQUEST_FILTERS = {
    "all",
    "approved",
    "available",
    "pending",
    "processing",
    "unavailable",
    "failed",
    "deleted",
    "completed",
}
_IMAGE_SIZES = {"w185", "w342", "w500", "w780", "original"}
_NEXT_IMAGE_WIDTHS = {
    "w185": 256,
    "w342": 384,
    "w500": 640,
    "w780": 828,
    "original": 1200,
}
_IMAGE_PROXY_FALLBACK_TTL_SEC = 120.0
_IMAGE_PROXY_FALLBACK_MAX_ENTRIES = 64
_IMAGE_PROXY_FALLBACK_LOCK = threading.Lock()
_IMAGE_PROXY_FALLBACK_UNTIL: dict[str, float] = {}
_IMAGE_CONTENT_TYPES = {
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/png": "image/png",
    "image/webp": "image/webp",
}
_IMAGE_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_REQUEST_METADATA_WORKERS = 8
_REQUEST_METADATA_TTL_SEC = 5 * 60
_REQUEST_METADATA_FAILURE_TTL_SEC = 30
_REQUEST_METADATA_MAX_ENTRIES = 512
_REQUEST_METADATA_FIELDS = (
    "title",
    "original_title",
    "date",
    "year",
    "poster_url",
    "backdrop_url",
    "rating",
)
_REQUEST_METADATA_LOCK = threading.Lock()
_REQUEST_METADATA_CACHE: dict[tuple[str, str, int, str], tuple[float, dict[str, object]]] = {}
_SEERR_LANGUAGE_RE = re.compile(r"^[a-z]{2}(?:-[A-Z]{2})?$")
_BCP47_LANG_RE = re.compile(r"^[A-Za-z]{2,3}$")
_BCP47_SCRIPT_RE = re.compile(r"^[A-Za-z]{4}$")
_BCP47_REGION_RE = re.compile(r"^(?:[A-Za-z]{2}|[0-9]{3})$")
_BCP47_VARIANT_RE = re.compile(r"^(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3})$")
_SEERR_LANG_ALIASES = {
    "in": "id",
    "iw": "he",
    "ji": "yi",
    "ara": "ar",
    "chi": "zh",
    "deu": "de",
    "eng": "en",
    "fra": "fr",
    "fre": "fr",
    "ger": "de",
    "heb": "he",
    "jpn": "ja",
    "pol": "pl",
    "por": "pt",
    "spa": "es",
    "zho": "zh",
}


def _parse_seerr_language(tag: object) -> str | None:
    """Parse a BCP-47 locale tag into a Seerr/TMDB language code, or None when invalid."""
    if tag is None or isinstance(tag, bool):
        return None
    raw = str(tag).strip()
    if not raw or len(raw) > 35:
        return None
    if any(ch in raw for ch in ("/", "\\", "..", "\x00", "\r", "\n", "\t", " ")):
        return None
    cleaned = raw.replace("_", "-")
    lowered = cleaned.lower()
    if lowered in {"auto", "x-pseudo", "*"}:
        return None

    parts = cleaned.split("-")
    if not parts or any(not part for part in parts):
        return None
    if not _BCP47_LANG_RE.fullmatch(parts[0]):
        return None
    lang = _SEERR_LANG_ALIASES.get(parts[0].lower(), parts[0].lower())
    if len(lang) != 2 or not lang.isalpha() or not lang.isascii():
        return None

    idx = 1
    script = ""
    region = ""
    seen_variants: set[str] = set()

    if idx < len(parts) and _BCP47_SCRIPT_RE.fullmatch(parts[idx]):
        script = parts[idx].title()
        idx += 1
    if idx < len(parts) and _BCP47_REGION_RE.fullmatch(parts[idx]):
        region = parts[idx].upper()
        idx += 1
    while idx < len(parts):
        part = parts[idx]
        if not _BCP47_VARIANT_RE.fullmatch(part):
            return None
        variant = part.lower()
        if variant in seen_variants:
            return None
        seen_variants.add(variant)
        idx += 1

    if lang == "zh":
        if script == "Hans":
            candidate = "zh-CN"
        elif region == "HK":
            candidate = "zh-HK"
        elif script == "Hant" or region in {"TW", "MO"}:
            candidate = "zh-TW"
        else:
            candidate = "zh-CN"
    elif lang == "pt" and region in {"BR", "PT"}:
        candidate = f"pt-{region}"
    else:
        candidate = lang

    return candidate if _SEERR_LANGUAGE_RE.fullmatch(candidate) else None


def normalize_seerr_language(tag: object) -> str:
    """Normalize a RelayTV or browser BCP-47 locale tag to a Seerr/TMDB language tag."""
    return _parse_seerr_language(tag) or "en"


def negotiate_seerr_accept_language(header: str | None) -> str | None:
    """Extract the highest-priority valid Seerr/TMDB language tag from Accept-Language."""
    if not header or not isinstance(header, str):
        return None
    parsed: list[tuple[float, int, str]] = []
    for index, raw_entry in enumerate(header.split(",")):
        entry = raw_entry.strip()
        if not entry:
            continue
        subparts = [p.strip() for p in entry.split(";")]
        tag = subparts[0]
        if not tag:
            continue
        q = 1.0
        valid_q = True
        for param in subparts[1:]:
            if "=" not in param:
                continue
            k, v = param.split("=", 1)
            if k.strip().lower() == "q":
                try:
                    q_val = float(v.strip())
                except ValueError:
                    valid_q = False
                    break
                if math.isnan(q_val) or q_val < 0.0 or q_val > 1.0:
                    valid_q = False
                    break
                q = q_val
        if not valid_q or q <= 0.0:
            continue
        parsed.append((q, index, tag))

    parsed.sort(key=lambda item: (-item[0], item[1]))
    for _q, _index, tag in parsed:
        if tag == "*":
            return None
        matched = _parse_seerr_language(tag)
        if matched:
            return matched
    return None


def _config_status(config: SeerrConfig) -> dict[str, object]:
    request_mode = _request_mode(config)
    return {
        "enabled": config.enabled,
        "configured": config.configured,
        "reachable": False,
        "server_url": config.server_url,
        "version": "",
        "application_title": "Seerr",
        "media_server_type": "unknown",
        "auth_mode": (
            "caller_session"
            if request_mode == "caller_session"
            else ("shared_api_key" if config.api_key else "none")
        ),
        "request_mode": request_mode,
        "shared_requests_enabled": config.shared_requests_enabled,
        "writes_allowed": bool(config.configured and request_mode == "shared_admin"),
        "request_user_id": config.request_user_id,
    }


def integration_status(*, probe: bool = True, session_id: str | None = None) -> dict[str, object]:
    config = SeerrConfig.current()
    out = _config_status(config)
    caller = seerr_sessions.status(session_id)
    out["caller_connected"] = bool(caller.get("connected"))
    out["writes_allowed"] = bool(
        config.configured
        and (
            out["request_mode"] == "shared_admin"
            or (out["request_mode"] == "caller_session" and caller.get("connected"))
        )
    )
    if caller.get("identity"):
        out["caller_identity"] = caller["identity"]
    if config.configuration_error:
        out["error"] = {
            "code": "seerr_invalid_configuration",
            "message": config.configuration_error,
        }
        return out
    if not config.enabled or not config.configured or not probe:
        return out
    started = time.monotonic()
    try:
        if _request_mode(config) == "caller_session":
            session = seerr_sessions.resolve(session_id)
            client = SeerrClient(config, session_cookie=session.cookie) if session else None
            out.update(_probe(config, client=client, public_only=session is None))
        else:
            out.update(_probe(config))
        logger.info(
            "seerr_status operation=status host=%s latency_ms=%d result=ok",
            _safe_host(config.server_url),
            int((time.monotonic() - started) * 1000),
        )
        return out
    except SeerrError as exc:
        if exc.code == "seerr_session_expired":
            seerr_sessions.retire(session_id)
            out["caller_connected"] = False
            out["writes_allowed"] = False
            out.pop("caller_identity", None)
        out["error"] = {"code": exc.code, "message": exc.message}
        logger.warning(
            "seerr_status operation=status host=%s latency_ms=%d result=%s",
            _safe_host(config.server_url),
            int((time.monotonic() - started) * 1000),
            exc.code,
        )
        return out


def test_connection() -> dict[str, object]:
    config = SeerrConfig.current()
    if not config.enabled:
        raise SeerrError("seerr_disabled", "Seerr integration is disabled", status_code=503)
    if config.configuration_error:
        raise SeerrError(
            "seerr_invalid_configuration",
            config.configuration_error,
            status_code=400,
        )
    if not config.configured:
        raise SeerrError(
            "seerr_not_configured",
            "Seerr server URL and API key are required",
            status_code=503,
        )
    status = _config_status(config)
    client = SeerrClient(config)
    if _request_mode(config) == "caller_session":
        status.update(_probe(config, client=client, public_only=True))
        seerr_sessions.probe_quick_connect(config)
        status["ok"] = True
        return status
    status.update(_probe(config, client=client))
    identity = client.get("/auth/me")
    if not isinstance(identity, dict):
        raise SeerrError(
            "seerr_invalid_response",
            "Seerr returned an unexpected identity response",
            status_code=502,
        )
    status["identity"] = {
        "id": _safe_int(identity.get("id")),
        "display_name": str(identity.get("displayName") or "").strip(),
        "username": str(identity.get("username") or "").strip(),
    }
    status["ok"] = True
    return status


def discover(
    section: str,
    page: int,
    *,
    session_id: str | None = None,
    language: str | None = None,
) -> dict[str, object]:
    path = _DISCOVER_PATHS.get(str(section or "").strip().lower())
    if path is None:
        raise _invalid("Unknown Seerr discovery section")
    page_number = _bounded_int(page, name="page", minimum=1, maximum=500)
    query_params: dict[str, object] = {"page": page_number}
    if language is not None:
        query_params["language"] = normalize_seerr_language(language)
    payload = _client(session_id=session_id).get(path, query=query_params)
    return _normalize_media_page(payload, fallback_page=page_number)


def search(
    query: str,
    page: int,
    *,
    session_id: str | None = None,
    language: str | None = None,
) -> dict[str, object]:
    text = str(query or "").strip()
    if not text or len(text) > 200:
        raise _invalid("Search query must contain between 1 and 200 characters")
    page_number = _bounded_int(page, name="page", minimum=1, maximum=500)
    query_params: dict[str, object] = {"query": text, "page": page_number}
    if language is not None:
        query_params["language"] = normalize_seerr_language(language)
    payload = _client(session_id=session_id).get("/search", query=query_params)
    return _normalize_media_page(payload, fallback_page=page_number)


def item_detail(
    media_type: str,
    media_id: int,
    *,
    session_id: str | None = None,
    language: str | None = None,
) -> dict[str, object]:
    kind = _media_type(media_type)
    tmdb_id = _bounded_int(media_id, name="media_id", minimum=1, maximum=2_147_483_647)
    client = _client(session_id=session_id)
    if language is not None:
        payload = client.get(
            f"/{kind}/{tmdb_id}",
            query={"language": normalize_seerr_language(language)},
        )
    else:
        payload = client.get(f"/{kind}/{tmdb_id}")
    if not isinstance(payload, dict):
        raise _invalid_upstream()
    item = _normalize_media(payload, fallback_type=kind)
    item.update(
        {
            "runtime_minutes": _runtime(payload, kind),
            "genres": _normalize_genres(payload.get("genres")),
            "tagline": _text(payload.get("tagline"), limit=300),
            "seasons": _normalize_seasons(payload.get("seasons")) if kind == "tv" else [],
        }
    )
    validated = _validated_playback(payload, media_type=kind, tmdb_id=tmdb_id)
    if validated:
        item["playback_available"] = True
        item["playback"] = {
            "provider": "jellyfin",
            "media_type": kind,
            "media_id": tmdb_id,
        }
    return item


def list_requests(
    *,
    take: int,
    skip: int,
    status_filter: str,
    session_id: str | None = None,
    language: str | None = None,
) -> dict[str, object]:
    take_number = _bounded_int(take, name="take", minimum=1, maximum=100)
    skip_number = _bounded_int(skip, name="skip", minimum=0, maximum=100_000)
    selected_filter = str(status_filter or "all").strip().lower()
    if selected_filter not in _REQUEST_FILTERS:
        raise _invalid("Unknown Seerr request filter")
    config, client = _client_with_config(session_id=session_id)
    query: dict[str, object] = {
        "take": take_number,
        "skip": skip_number,
        "filter": selected_filter,
        "sort": "added",
        "sortDirection": "desc",
    }
    if config.shared_requests_enabled and config.request_user_id is not None:
        query["requestedBy"] = config.request_user_id
    payload = client.get("/request", query=query)
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise _invalid_upstream()
    page_info = payload.get("pageInfo") if isinstance(payload.get("pageInfo"), dict) else {}
    results = [
        normalized
        for raw in payload["results"]
        if (normalized := _normalize_request(raw)) is not None
    ]
    _enrich_request_metadata(
        config, client, results, language=language, session_id=session_id
    )
    return {
        "page": _safe_int(page_info.get("page")) or (skip_number // take_number) + 1,
        "total_pages": _safe_int(page_info.get("pages")),
        "total_results": _safe_int(page_info.get("results")),
        "take": take_number,
        "skip": skip_number,
        "results": results,
    }


def list_users() -> list[dict[str, object]]:
    payload = _client().get(
        "/user",
        query={"take": 100, "skip": 0, "sort": "displayname", "sortDirection": "asc"},
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise _invalid_upstream()
    users = []
    for raw in payload["results"]:
        if not isinstance(raw, dict):
            continue
        user_id = _safe_int(raw.get("id"))
        if user_id <= 0:
            continue
        users.append(
            {
                "id": user_id,
                "display_name": _text(raw.get("displayName"), limit=150),
                "username": _text(raw.get("username"), limit=150),
            }
        )
    return users


def create_request(
    *,
    media_type: str,
    media_id: int,
    seasons: list[int] | str | None,
    is_4k: bool,
    session_id: str | None = None,
) -> dict[str, object]:
    kind = _media_type(media_type)
    tmdb_id = _bounded_int(media_id, name="media_id", minimum=1, maximum=2_147_483_647)
    config, client = _client_with_config(session_id=session_id)
    request_mode = _request_mode(config)
    if request_mode == "disabled":
        raise SeerrError(
            "seerr_requests_disabled",
            "Seerr requests are disabled",
            status_code=403,
        )
    request_body: dict[str, object] = {
        "mediaType": kind,
        "mediaId": tmdb_id,
        "is4k": bool(is_4k),
    }
    if kind == "tv":
        request_body["seasons"] = _normalize_requested_seasons(seasons)
    elif seasons not in (None, [], ""):
        raise _invalid("Seasons can only be selected for TV requests")
    if request_mode == "shared_admin" and config.request_user_id is not None:
        request_body["userId"] = config.request_user_id
    response = client.request_json_response("POST", "/request", body=request_body)
    if response.status == 202:
        return {
            "created": False,
            "reason": "no_requestable_seasons",
            "media_type": kind,
            "media_id": tmdb_id,
        }
    if not isinstance(response.data, dict):
        raise _invalid_upstream()
    media = response.data.get("media") if isinstance(response.data.get("media"), dict) else {}
    return {
        "created": True,
        "request": {
            "request_id": _safe_int(response.data.get("id")),
            "status": _REQUEST_STATUSES.get(_safe_int(response.data.get("status")), "unknown"),
            "media_type": _media_type_or_none(media.get("mediaType")) or kind,
            "media_id": _safe_int(media.get("tmdbId")) or tmdb_id,
            "media_status": _MEDIA_STATUSES.get(_safe_int(media.get("status")), "unknown"),
            "is_4k": bool(response.data.get("is4k")),
        },
    }


def playback_action(
    *,
    media_type: str,
    media_id: int,
    command: str,
    session_id: str | None = None,
) -> dict[str, object]:
    kind = _media_type(media_type)
    tmdb_id = _bounded_int(media_id, name="media_id", minimum=1, maximum=2_147_483_647)
    selected = str(command or "").strip().lower()
    if selected not in {"play_now", "play_next", "play_last"}:
        raise _invalid("Playback command must be play_now, play_next, or play_last")
    config, client = _client_with_config(session_id=session_id)
    payload = client.get(f"/{kind}/{tmdb_id}")
    if not isinstance(payload, dict):
        raise _invalid_upstream()
    if not _operation_current(config, session_id):
        raise SeerrError(
            "seerr_playback_unavailable",
            "The Seerr configuration changed; try again",
            status_code=409,
        )
    validated = _validated_playback(payload, media_type=kind, tmdb_id=tmdb_id)
    if not validated:
        raise SeerrError(
            "seerr_playback_unavailable",
            "This Seerr item is not validated on RelayTV's active media server",
            status_code=409,
        )
    caller_user_id = ""
    if _request_mode(config) == "caller_session":
        caller_session = seerr_sessions.resolve(session_id)
        if caller_session is not None:
            caller_user_id = str(getattr(caller_session, "jellyfin_user_id", "") or "").strip()
    dispatch_kwargs: dict[str, object] = {
        "command": selected,
        "guard": lambda: _operation_current(config, session_id),
    }
    if caller_user_id:
        dispatch_kwargs["caller_user_id"] = caller_user_id
    try:
        result = jellyfin_service.dispatch_external_item(
            validated,
            **dispatch_kwargs,
        )
    except Exception:
        logger.warning(
            "seerr_playback_failed operation=playback host=%s media_type=%s result=dispatch_failed",
            _safe_host(config.server_url),
            kind,
        )
        raise SeerrError(
            "seerr_playback_failed",
            "RelayTV could not start Jellyfin playback",
            status_code=502,
        ) from None
    if not bool(result.get("ok")):
        raise SeerrError(
            "seerr_playback_unavailable",
            "The validated Jellyfin playback target changed; try again",
            status_code=409,
            upstream_status=None,
        )
    return {
        "ok": True,
        "media_type": kind,
        "media_id": tmdb_id,
        "command": selected,
        "queued": str(result.get("action") or "").strip() == "queue_only",
        "suppressed": bool(
            result.get("suppressed_duplicate") or result.get("suppressed_duplicate_ui_action")
        ),
    }


def _use_next_image_fallback(server_url: str) -> bool:
    if not server_url:
        return False
    now = time.monotonic()
    with _IMAGE_PROXY_FALLBACK_LOCK:
        until = _IMAGE_PROXY_FALLBACK_UNTIL.get(server_url, 0.0)
        if until > now:
            return True
        _IMAGE_PROXY_FALLBACK_UNTIL.pop(server_url, None)
    return False


def _set_next_image_fallback(server_url: str, enabled: bool) -> None:
    if not server_url:
        return
    now = time.monotonic()
    with _IMAGE_PROXY_FALLBACK_LOCK:
        if enabled:
            _IMAGE_PROXY_FALLBACK_UNTIL[server_url] = now + _IMAGE_PROXY_FALLBACK_TTL_SEC
            for candidate, expires_at in list(_IMAGE_PROXY_FALLBACK_UNTIL.items()):
                if expires_at <= now:
                    _IMAGE_PROXY_FALLBACK_UNTIL.pop(candidate, None)
            while len(_IMAGE_PROXY_FALLBACK_UNTIL) > _IMAGE_PROXY_FALLBACK_MAX_ENTRIES:
                oldest = min(
                    _IMAGE_PROXY_FALLBACK_UNTIL,
                    key=lambda item: _IMAGE_PROXY_FALLBACK_UNTIL[item],
                )
                _IMAGE_PROXY_FALLBACK_UNTIL.pop(oldest, None)
        else:
            _IMAGE_PROXY_FALLBACK_UNTIL.pop(server_url, None)


def _clear_image_proxy_fallback_cache() -> None:
    with _IMAGE_PROXY_FALLBACK_LOCK:
        _IMAGE_PROXY_FALLBACK_UNTIL.clear()


def _fetch_seerr_next_image(
    client: SeerrClient,
    selected_size: str,
    quoted_path: str,
) -> SeerrBinaryResponse:
    return client.get_binary(
        "/_next/image",
        query={
            "url": f"https://image.tmdb.org/t/p/{selected_size}/{quoted_path}",
            "w": _NEXT_IMAGE_WIDTHS[selected_size],
            "q": 75,
        },
        auth=False,
    )


def image(size: str, image_path: str) -> SeerrBinaryResponse:
    selected_size = str(size or "").strip().lower()
    selected_path = str(image_path or "").strip().lstrip("/")
    if selected_size not in _IMAGE_SIZES or not _IMAGE_PATH_RE.fullmatch(selected_path):
        raise _invalid("Invalid Seerr image path or size")
    config = _base_config()
    client = SeerrClient(config)
    quoted_path = urllib.parse.quote(selected_path, safe="")
    proxy_path = f"/imageproxy/tmdb/t/p/{selected_size}/{quoted_path}"
    server_key = config.server_url
    used_fallback = False

    if _use_next_image_fallback(server_key):
        try:
            response = _fetch_seerr_next_image(client, selected_size, quoted_path)
            used_fallback = True
        except SeerrError as exc:
            if exc.status_code != 404:
                raise
            _set_next_image_fallback(server_key, False)
            response = client.get_binary(proxy_path, auth=False)
    else:
        try:
            response = client.get_binary(proxy_path, auth=False)
        except SeerrError as exc:
            if exc.status_code != 404:
                raise
            # Seerr disables /imageproxy/tmdb unless "Enable Image Caching" is turned on;
            # fall back to Seerr's own same-origin Next.js image optimizer endpoint.
            response = _fetch_seerr_next_image(client, selected_size, quoted_path)
            used_fallback = True

    content_type = _IMAGE_CONTENT_TYPES.get(response.content_type.strip().lower())
    if content_type is None:
        raise SeerrError(
            "seerr_invalid_response",
            "Seerr returned an unexpected image response",
            status_code=502,
        )
    if used_fallback:
        _set_next_image_fallback(server_key, True)
    if response.content_type != content_type:
        return SeerrBinaryResponse(
            content=response.content,
            content_type=content_type,
            cache_control=response.cache_control,
            etag=response.etag,
            last_modified=response.last_modified,
        )
    return response


def _client(*, session_id: str | None = None) -> SeerrClient:
    return _client_with_config(session_id=session_id)[1]


def _base_config() -> SeerrConfig:
    config = SeerrConfig.current()
    if not config.enabled:
        raise SeerrError("seerr_disabled", "Seerr integration is disabled", status_code=503)
    if config.configuration_error:
        raise SeerrError(
            "seerr_invalid_configuration",
            config.configuration_error,
            status_code=400,
        )
    if not config.configured:
        requirement = (
            "Seerr server URL is required"
            if _request_mode(config) == "caller_session"
            else "Seerr server URL and API key are required"
        )
        raise SeerrError(
            "seerr_not_configured",
            requirement,
            status_code=503,
        )
    return config


def _client_with_config(*, session_id: str | None = None) -> tuple[SeerrConfig, SeerrClient]:
    config = _base_config()
    if _request_mode(config) == "caller_session":
        session = seerr_sessions.resolve(session_id)
        if session is None:
            raise SeerrError(
                "seerr_session_required",
                "Connect your Seerr account to continue",
                status_code=401,
            )
        return config, SeerrClient(config, session_cookie=session.cookie)
    return config, SeerrClient(config)


def _request_mode(config: SeerrConfig) -> str:
    request_mode = str(getattr(config, "request_mode", "") or "").strip()
    if request_mode in {"disabled", "shared_admin", "caller_session"}:
        return request_mode
    return "shared_admin" if config.shared_requests_enabled else "disabled"


def _operation_current(config: SeerrConfig, session_id: str | None) -> bool:
    if SeerrConfig.current() != config:
        return False
    if _request_mode(config) != "caller_session":
        return True
    return seerr_sessions.resolve(session_id) is not None


def _normalize_media_page(payload: object, *, fallback_page: int) -> dict[str, object]:
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise _invalid_upstream()
    results = []
    for raw in payload["results"]:
        if not isinstance(raw, dict):
            continue
        kind = _media_type_or_none(raw.get("mediaType"))
        if kind is None:
            continue
        results.append(_normalize_media(raw, fallback_type=kind))
    return {
        "page": _safe_int(payload.get("page")) or fallback_page,
        "total_pages": _safe_int(payload.get("totalPages")),
        "total_results": _safe_int(payload.get("totalResults")),
        "results": results,
    }


def _normalize_media(raw: dict, *, fallback_type: str) -> dict[str, object]:
    kind = _media_type_or_none(raw.get("mediaType")) or fallback_type
    title = raw.get("title") if kind == "movie" else raw.get("name")
    original_title = raw.get("originalTitle") if kind == "movie" else raw.get("originalName")
    date = raw.get("releaseDate") if kind == "movie" else raw.get("firstAirDate")
    media_info = raw.get("mediaInfo") if isinstance(raw.get("mediaInfo"), dict) else {}
    request_summary = _latest_request(media_info.get("requests"))
    return {
        "media_type": kind,
        "media_id": _safe_int(raw.get("id")) or _safe_int(media_info.get("tmdbId")),
        "title": _text(title, limit=300),
        "original_title": _text(original_title, limit=300),
        "date": _text(date, limit=40),
        "year": _year(date),
        "overview": _text(raw.get("overview"), limit=600),
        "poster_url": _image_url(raw.get("posterPath"), "w342"),
        "backdrop_url": _image_url(raw.get("backdropPath"), "w780"),
        "rating": _safe_float(raw.get("voteAverage")),
        "media_status": _MEDIA_STATUSES.get(_safe_int(media_info.get("status")), "unknown"),
        "request": request_summary,
        "playback_available": False,
    }


def _validated_playback(
    payload: dict[str, object], *, media_type: str, tmdb_id: int
) -> dict[str, object]:
    media_info = payload.get("mediaInfo")
    if not isinstance(media_info, dict):
        return {}
    item_id = str(
        media_info.get("jellyfinMediaId") or media_info.get("JellyfinMediaId") or ""
    ).strip()
    if not item_id:
        return {}
    try:
        return jellyfin_service.validate_external_item(
            item_id,
            media_type=media_type,
            tmdb_id=tmdb_id,
        )
    except Exception:
        return {}


def _normalize_request(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, dict):
        return None
    media = raw.get("media") if isinstance(raw.get("media"), dict) else {}
    kind = _media_type_or_none(media.get("mediaType"))
    if kind is None:
        return None
    return {
        "request_id": _safe_int(raw.get("id")),
        "status": _REQUEST_STATUSES.get(_safe_int(raw.get("status")), "unknown"),
        "media_type": kind,
        "media_id": _safe_int(media.get("tmdbId")),
        "media_status": _MEDIA_STATUSES.get(_safe_int(media.get("status")), "unknown"),
        "is_4k": bool(raw.get("is4k")),
        "created_at": _text(raw.get("createdAt"), limit=40),
        "updated_at": _text(raw.get("updatedAt"), limit=40),
    }


def _enrich_request_metadata(
    config: SeerrConfig,
    client: SeerrClient,
    results: list[dict[str, object]],
    *,
    language: str | None = None,
    session_id: str | None = None,
) -> None:
    # The language fetched must be the one the cache key names: an empty value
    # means the server default, not normalize_seerr_language's "en".
    fetch_lang = normalize_seerr_language(language) if str(language or "").strip() else None
    cache_lang = fetch_lang if fetch_lang is not None else "__default__"
    targets: dict[tuple[str, str, int, str], list[dict[str, object]]] = {}
    misses: dict[tuple[str, str, int, str], tuple[str, int]] = {}
    for item in results:
        kind = _media_type_or_none(item.get("media_type"))
        media_id = _safe_int(item.get("media_id"))
        if kind is None or media_id <= 0:
            continue
        key = (config.server_url, kind, media_id, cache_lang)
        targets.setdefault(key, []).append(item)
        cached = _request_metadata_cache_get(key)
        if cached is None:
            misses[key] = (kind, media_id)
        elif cached:
            item.update(cached)

    if not misses:
        return
    with ThreadPoolExecutor(
        max_workers=min(_REQUEST_METADATA_WORKERS, len(misses)),
        thread_name_prefix="relaytv-seerr-metadata",
    ) as executor:
        futures = {
            executor.submit(_fetch_request_metadata, client, kind, media_id, language=fetch_lang): key
            for key, (kind, media_id) in misses.items()
        }
        for future in as_completed(futures):
            key = futures[future]
            kind, media_id = misses[key]
            try:
                metadata = future.result()
                ttl = _REQUEST_METADATA_TTL_SEC
            except SeerrError as exc:
                metadata = {}
                ttl = _REQUEST_METADATA_FAILURE_TTL_SEC
                logger.warning(
                    "seerr_request_metadata host=%s media_type=%s media_id=%d result=%s",
                    _safe_host(config.server_url),
                    kind,
                    media_id,
                    exc.code,
                )
                if exc.code == "seerr_session_expired":
                    seerr_sessions.retire(session_id)
                if exc.upstream_status in {401, 403}:
                    # A refusal is about this caller, but the cache is shared:
                    # storing it would blank the title for everyone else.
                    continue
            except Exception:
                metadata = {}
                ttl = _REQUEST_METADATA_FAILURE_TTL_SEC
                logger.warning(
                    "seerr_request_metadata host=%s media_type=%s media_id=%d result=unexpected_error",
                    _safe_host(config.server_url),
                    kind,
                    media_id,
                )
            _request_metadata_cache_set(key, metadata, ttl_sec=ttl)
            if metadata:
                for item in targets[key]:
                    item.update(metadata)


def _fetch_request_metadata(
    client: SeerrClient,
    kind: str,
    media_id: int,
    *,
    language: str | None = None,
) -> dict[str, object]:
    if language is not None:
        payload = client.get(
            f"/{kind}/{media_id}",
            query={"language": normalize_seerr_language(language)},
        )
    else:
        payload = client.get(f"/{kind}/{media_id}")
    if not isinstance(payload, dict):
        raise _invalid_upstream()
    returned_id = _safe_int(payload.get("id"))
    returned_kind = _media_type_or_none(payload.get("mediaType"))
    if returned_id != media_id or (returned_kind is not None and returned_kind != kind):
        raise _invalid_upstream()
    normalized = _normalize_media(payload, fallback_type=kind)
    return {field: normalized[field] for field in _REQUEST_METADATA_FIELDS}


def _request_metadata_cache_get(
    key: tuple[str, str, int, str],
) -> dict[str, object] | None:
    now = time.monotonic()
    with _REQUEST_METADATA_LOCK:
        cached = _REQUEST_METADATA_CACHE.get(key)
        if cached is None:
            return None
        expires_at, metadata = cached
        if expires_at <= now:
            _REQUEST_METADATA_CACHE.pop(key, None)
            return None
        return dict(metadata)


def _request_metadata_cache_set(
    key: tuple[str, str, int, str], metadata: dict[str, object], *, ttl_sec: float
) -> None:
    now = time.monotonic()
    with _REQUEST_METADATA_LOCK:
        _REQUEST_METADATA_CACHE[key] = (now + max(1.0, float(ttl_sec)), dict(metadata))
        for candidate, (expires_at, _) in list(_REQUEST_METADATA_CACHE.items()):
            if expires_at <= now:
                _REQUEST_METADATA_CACHE.pop(candidate, None)
        while len(_REQUEST_METADATA_CACHE) > _REQUEST_METADATA_MAX_ENTRIES:
            oldest = min(_REQUEST_METADATA_CACHE, key=lambda item: _REQUEST_METADATA_CACHE[item][0])
            _REQUEST_METADATA_CACHE.pop(oldest, None)


def _clear_request_metadata_cache() -> None:
    with _REQUEST_METADATA_LOCK:
        _REQUEST_METADATA_CACHE.clear()


def _latest_request(value: object) -> dict[str, object] | None:
    if not isinstance(value, list):
        return None
    requests = [item for item in value if isinstance(item, dict)]
    if not requests:
        return None
    raw = max(requests, key=lambda item: _safe_int(item.get("id")))
    return {
        "request_id": _safe_int(raw.get("id")),
        "status": _REQUEST_STATUSES.get(_safe_int(raw.get("status")), "unknown"),
        "is_4k": bool(raw.get("is4k")),
    }


def _normalize_genres(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [
        {"id": _safe_int(item.get("id")), "name": _text(item.get("name"), limit=100)}
        for item in value
        if isinstance(item, dict) and _text(item.get("name"), limit=100)
    ]


def _normalize_seasons(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    seasons = []
    for item in value:
        if not isinstance(item, dict):
            continue
        number = _safe_int(item.get("seasonNumber"))
        if number < 0:
            continue
        seasons.append(
            {
                "season_number": number,
                "name": _text(item.get("name"), limit=150),
                "episode_count": max(0, _safe_int(item.get("episodeCount"))),
                "air_date": _text(item.get("airDate"), limit=40),
                "poster_url": _image_url(item.get("posterPath"), "w342"),
            }
        )
    return seasons


def _runtime(payload: dict, kind: str) -> int:
    if kind == "movie":
        return max(0, _safe_int(payload.get("runtime")))
    values = payload.get("episodeRunTime")
    if not isinstance(values, list):
        return 0
    return next((number for value in values if (number := _safe_int(value)) > 0), 0)


def _normalize_requested_seasons(value: list[int] | str | None) -> list[int] | str:
    if value is None or value == "all":
        return "all"
    if not isinstance(value, list) or not value or len(value) > 100:
        raise _invalid("Select between 1 and 100 TV seasons, or all seasons")
    seasons = []
    for raw in value:
        number = _bounded_int(raw, name="season", minimum=0, maximum=10_000)
        if number not in seasons:
            seasons.append(number)
    return seasons


def _image_url(value: object, size: str) -> str:
    path = str(value or "").strip().lstrip("/")
    if not _IMAGE_PATH_RE.fullmatch(path):
        return ""
    return f"/seerr/image/{size}/{urllib.parse.quote(path, safe='')}"


def _media_type(value: object) -> str:
    kind = _media_type_or_none(value)
    if kind is None:
        raise _invalid("Media type must be movie or tv")
    return kind


def _media_type_or_none(value: object) -> str | None:
    kind = str(value or "").strip().lower()
    return kind if kind in {"movie", "tv"} else None


def _bounded_int(value: object, *, name: str, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise _invalid(f"{name} must be an integer") from None
    if number < minimum or number > maximum:
        raise _invalid(f"{name} must be between {minimum} and {maximum}")
    return number


def _year(value: object) -> int | None:
    text = str(value or "").strip()
    if len(text) >= 4 and text[:4].isdigit():
        year = int(text[:4])
        if 1800 <= year <= 3000:
            return year
    return None


def _text(value: object, *, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _safe_float(value: object) -> float:
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return 0.0


def _invalid(message: str) -> SeerrError:
    return SeerrError("seerr_invalid_request", message, status_code=400)


def _invalid_upstream() -> SeerrError:
    return SeerrError(
        "seerr_invalid_response",
        "Seerr returned an unexpected response shape",
        status_code=502,
    )


def _probe(
    config: SeerrConfig,
    *,
    client: SeerrClient | None = None,
    public_only: bool = False,
) -> dict[str, object]:
    active_client = client or SeerrClient(config)
    status = active_client.get("/status", query={"checkUpdateAvailable": False}, auth=False)
    if not isinstance(status, dict):
        raise SeerrError(
            "seerr_invalid_response",
            "Seerr returned an unexpected response shape",
            status_code=502,
        )
    out = {
        "reachable": True,
        "version": str(status.get("version") or "").strip(),
    }
    if public_only:
        return out
    settings = active_client.get("/settings/main")
    if not isinstance(settings, dict):
        raise SeerrError(
            "seerr_invalid_response",
            "Seerr returned an unexpected response shape",
            status_code=502,
        )
    out.update(
        {
            "application_title": str(settings.get("applicationTitle") or "Seerr").strip()
            or "Seerr",
            "media_server_type": _MEDIA_SERVER_TYPES.get(
                _safe_int(settings.get("mediaServerType")), "unknown"
            ),
        }
    )
    return out


def _safe_int(value: object) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _safe_host(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        return str(urlsplit(url).hostname or "")
    except ValueError:
        return ""
