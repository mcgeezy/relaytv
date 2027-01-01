# SPDX-License-Identifier: GPL-3.0-only
import copy
import inspect
import os
import json
import threading
import time
import re
import platform
import tempfile
import uuid
from time import monotonic_ns
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from . import cec_policy, drm_qt
from .config import (
    env_bool as _env_bool,
    normalize_drm_connector as _normalize_drm_connector,
    normalize_drm_mode as _normalize_drm_mode,
    normalize_jellyfin_cast_watch_attribution as _normalize_jellyfin_cast_watch_attribution,
    normalize_media_lang_list as _normalize_media_lang_list,
    normalize_video_mode as _normalize_video_mode,
    seerr_settings_from_env,
)
from .i18n import (
    normalize_clock_format as _normalize_clock_format,
    normalize_locale_setting as _normalize_locale,
)
from .media_identity import (
    build_iptv_sentinel_url,
    build_jellyfin_sentinel_url,
    build_plex_sentinel_url,
    is_sentinel_media_url,
)
from .resolver import provider_from_url
from .settings_registry import (
    ALLOWED_SETTING_KEYS as _ALLOWED_SETTING_KEYS,
    default_idle_panels as _default_idle_panels,
    default_upload_settings as _default_upload_settings,  # noqa: F401
    default_weather_settings as _default_weather_settings,
    normalize_flag_str_01 as _normalize_flag_str_01,
    normalize_idle_panels as _normalize_idle_panels,  # noqa: F401
    normalize_idle_qr_size as _normalize_idle_qr_size,
    normalize_invidious_base as _normalize_invidious_base,
    normalize_jellyfin_auth_mode as _normalize_jellyfin_auth_mode,
    normalize_jellyfin_playback_mode as _normalize_jellyfin_playback_mode,
    normalize_jellyfin_server_type as _normalize_jellyfin_server_type,
    normalize_plex_max_bitrate as _normalize_plex_max_bitrate,  # noqa: F401
    normalize_plex_playback_mode as _normalize_plex_playback_mode,  # noqa: F401
    normalize_quality_cap as _normalize_quality_cap,
    normalize_quality_mode as _normalize_quality_mode,
    normalize_settings_values as _normalize_settings_values,
    normalize_upload_settings as _normalize_upload_settings,
    normalize_volume as _normalize_volume,
    normalize_weather_settings as _normalize_weather_settings,  # noqa: F401
)
from . import ytdlp_format_policy
from .debug import get_logger
from .state_schema import (
    CURRENT_SCHEMA_VERSIONS as CURRENT_SCHEMA_VERSIONS,
    HISTORY_SCHEMA_VERSION,
    MIGRATION_TABLE as MIGRATION_TABLE,
    QUEUE_SCHEMA_VERSION,
    SESSION_SCHEMA_VERSION,
    SETTINGS_SCHEMA_VERSION as SETTINGS_SCHEMA_VERSION,
    StateSchemaError,
    backup_forward_version_file,
    decode_state_envelope,
    migrate_history_v0_to_v1 as migrate_history_v0_to_v1,
    migrate_queue_v0_to_v1 as migrate_queue_v0_to_v1,
    migrate_session_v0_to_v1 as migrate_session_v0_to_v1,
    migrate_settings_v0_to_v1 as migrate_settings_v0_to_v1,
    quarantine_corrupt_file,
    wrap_history_envelope,
    wrap_queue_envelope,
    wrap_settings_envelope,
)


logger = get_logger("state")

# =========================
# Persistent state (queue + history)
# =========================

STATE_DIR = os.getenv("RELAYTV_STATE_DIR") or os.getenv("BRAVECAST_STATE_DIR", "/data")
QUEUE_STATE_FILE = os.getenv("RELAYTV_QUEUE_FILE") or os.getenv(
    "BRAVECAST_QUEUE_FILE", "queue.json"
)
HISTORY_STATE_FILE = os.getenv("RELAYTV_HISTORY_FILE") or os.getenv(
    "BRAVECAST_HISTORY_FILE", "history.json"
)
SESSION_STATE_FILE = os.getenv("RELAYTV_SESSION_FILE") or os.getenv(
    "BRAVECAST_SESSION_FILE", "session.json"
)
SETTINGS_STATE_FILE = os.getenv("RELAYTV_SETTINGS_FILE") or os.getenv(
    "BRAVECAST_SETTINGS_FILE", "settings.json"
)
HISTORY_LIMIT = int(
    os.getenv("RELAYTV_HISTORY_LIMIT") or os.getenv("BRAVECAST_HISTORY_LIMIT", "200")
)


def _default_ytdlp_format() -> str:
    """Default to provider auto-selection unless explicitly overridden."""
    env_fmt = (os.getenv("YTDLP_FORMAT") or "").strip()
    if env_fmt:
        return env_fmt

    # Raspberry Pi / arm64 defaults to the same 1080p non-AV1 selector as other
    # hosts unless explicitly overridden.
    arch = (platform.machine() or "").lower()
    if arch in ("aarch64", "arm64"):
        arm_cap = (os.getenv("RELAYTV_ARM_DEFAULT_QUALITY") or "1080").strip()
        if arm_cap not in {"360", "480", "720", "1080"}:
            arm_cap = "1080"
        return f"bestvideo[vcodec!*=av01][height<={arm_cap}][fps<=60]+bestaudio/best[vcodec!*=av01][height<={arm_cap}]/best"

    # Universal default for unknown providers: avoid AV1-heavy picks while
    # still allowing split streams where that is the only good choice.
    return "bestvideo[vcodec!*=av01][height<=1080][fps<=60]+bestaudio/best[vcodec!*=av01]/best"


def _normalize_ytdlp_format(v: str | None) -> str:
    """Normalize UI shorthand values into concrete yt-dlp format expressions."""
    s = (v or "").strip()
    # Common operator error from env paste: "YTDLP_FORMAT=<expr>"
    if s.upper().startswith("YTDLP_FORMAT="):
        s = s.split("=", 1)[1].strip()
    # Trim accidental wrapping quotes.
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()

    raw = s.lower()
    if not raw:
        return _default_ytdlp_format()
    if raw == "worst":
        return "worst"
    expanded = ytdlp_format_policy.expand_height_shorthand(raw)
    if expanded is not None:
        return expanded
    # Ensure a broad fallback exists so providers with odd format catalogs still play.
    out = s
    if "/best" not in out:
        out = f"{out}/best"
    return out


def _ensure_state_dir() -> None:
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
    except Exception:
        # If we can't create it, we'll fall back to in-memory only.
        pass


def _state_path(name: str) -> str:
    return os.path.join(STATE_DIR, name)


_MISSING_STATE = object()


def _load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        quarantine_path = quarantine_corrupt_file(path, reason="invalid_json")
        if quarantine_path is not None:
            _record_corrupt_warning(
                path,
                quarantine_path=quarantine_path,
                reason="invalid_json",
            )
        else:
            logger.warning("state_read_invalid_json path=%s error=%s", path, exc)
        return default
    except Exception as exc:
        logger.warning("state_read_failed path=%s error=%s", path, exc)
        return default


def _load_store_envelope(store: str, path: str):
    """Read, validate, and migrate a versioned state file (or quarantine if malformed)."""
    raw = _load_json(path, _MISSING_STATE)
    if raw is _MISSING_STATE:
        return None
    try:
        decoded = decode_state_envelope(store, raw)
    except StateSchemaError as exc:
        quarantine_path = quarantine_corrupt_file(path, reason="invalid_structure")
        if quarantine_path is not None:
            _record_corrupt_warning(
                path,
                quarantine_path=quarantine_path,
                reason="invalid_structure",
            )
        logger.warning("state_invalid_schema store=%s path=%s error=%s", store, path, exc)
        return None
    if decoded.forward_version:
        logger.warning(
            "state_forward_schema_version store=%s path=%s schema_version=%d supported=%d",
            store,
            path,
            decoded.source_version,
            decoded.target_version,
        )
        _record_forward_version_warning(
            path,
            schema_version=decoded.source_version,
            supported_version=decoded.target_version,
        )
    return decoded


_FORWARD_BACKUP_CHECKED_LOCK = threading.Lock()
_FORWARD_BACKUP_CHECKED_PATHS: set[str] = set()


def _atomic_write_json(path: str, obj, *, fsync: bool = False) -> bool:
    """Best-effort atomic write (same filesystem). Returns True on success.

    Used to return None and swallow every failure into a log line, which meant
    a full or read-only disk produced a successful API response and state that
    silently reverted on restart. Callers get the outcome now, and
    ``persistence_health()`` records it either way.
    """
    tmp = None
    try:
        _ensure_state_dir()
        checked_abs_path: str | None = None
        if (
            isinstance(obj, dict)
            and isinstance(obj.get("schema_version"), int)
            and not isinstance(obj.get("schema_version"), bool)
        ):
            abs_path = os.path.abspath(path)
            with _FORWARD_BACKUP_CHECKED_LOCK:
                need_backup_check = abs_path not in _FORWARD_BACKUP_CHECKED_PATHS
            if need_backup_check:
                target_version = int(obj["schema_version"])
                backed_up = backup_forward_version_file(path, supported_version=target_version)
                if backed_up is not None:
                    existing_version, backup_path = backed_up
                    _record_forward_version_warning(
                        path,
                        schema_version=existing_version,
                        supported_version=target_version,
                        backup_path=backup_path,
                    )
                checked_abs_path = abs_path
        # Use a per-write unique temp file so concurrent writers don't stomp one
        # another and race on a shared "*.tmp" path.
        fd, tmp = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=os.path.dirname(path) or None
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        tmp = None
        if checked_abs_path is not None:
            with _FORWARD_BACKUP_CHECKED_LOCK:
                _FORWARD_BACKUP_CHECKED_PATHS.add(checked_abs_path)
        return True
    except Exception as e:
        logger.warning("state_write_failed path=%s error=%s", path, e)
        _record_write_failure(path, e)
        return False
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:
                pass


# --- Persistence health -------------------------------------------------------

_HEALTH_LOCK = threading.Lock()
_WRITE_FAILURES: dict[str, dict[str, object]] = {}
_HEALTH_WARNINGS: dict[str, dict[str, object]] = {}


def _record_write_failure(path: str, error: BaseException) -> None:
    name = os.path.basename(str(path or "")) or "unknown"
    with _HEALTH_LOCK:
        entry = _WRITE_FAILURES.setdefault(name, {"count": 0, "last_error": "", "last_unix": 0.0})
        entry["count"] = int(entry.get("count") or 0) + 1
        # Type and message only: a path can name a mount an operator has not
        # asked us to publish, and this is surfaced through /status.
        entry["last_error"] = f"{type(error).__name__}: {error}"[:200]
        entry["last_unix"] = time.time()


def _record_write_success(path: str) -> None:
    name = os.path.basename(str(path or "")) or "unknown"
    with _HEALTH_LOCK:
        _WRITE_FAILURES.pop(name, None)


def _record_corrupt_warning(path: str, *, quarantine_path: str, reason: str) -> None:
    name = os.path.basename(str(path or "")) or "unknown"
    quarantine_name = os.path.basename(str(quarantine_path or ""))
    with _HEALTH_LOCK:
        prev = _HEALTH_WARNINGS.get(name) or {}
        count = int(prev.get("count") or 0) + 1 if prev.get("kind") == "corrupt_quarantined" else 1
        _HEALTH_WARNINGS[name] = {
            "kind": "corrupt_quarantined",
            "reason": str(reason or "invalid_json"),
            "quarantine_file": quarantine_name,
            "count": count,
            "last_unix": time.time(),
        }


def _record_forward_version_warning(
    path: str,
    *,
    schema_version: int,
    supported_version: int,
    backup_path: str = "",
) -> None:
    name = os.path.basename(str(path or "")) or "unknown"
    backup_name = os.path.basename(str(backup_path or "")) if backup_path else ""
    with _HEALTH_LOCK:
        prev = _HEALTH_WARNINGS.get(name) or {}
        if prev.get("kind") == "forward_schema_version":
            count = int(prev.get("count") or 0) + 1
            if not backup_name:
                backup_name = str(prev.get("backup_file") or "")
        else:
            count = 1
        _HEALTH_WARNINGS[name] = {
            "kind": "forward_schema_version",
            "schema_version": int(schema_version),
            "supported_version": int(supported_version),
            "backup_file": backup_name,
            "count": count,
            "last_unix": time.time(),
        }


def persistence_health() -> dict[str, object]:
    """Report durable-write health for /status.

    A device whose disk stopped accepting writes used to look completely
    healthy while quietly discarding every setting and queue change.
    """
    with _HEALTH_LOCK:
        failures = {name: dict(entry) for name, entry in _WRITE_FAILURES.items()}
        warnings = {name: dict(entry) for name, entry in _HEALTH_WARNINGS.items()}
    out: dict[str, object] = {"ok": not failures, "failing": failures}
    if warnings:
        out["warnings"] = warnings
    return out


def reset_persistence_health_for_tests() -> None:
    with _HEALTH_LOCK:
        _WRITE_FAILURES.clear()
        _HEALTH_WARNINGS.clear()
    with _FORWARD_BACKUP_CHECKED_LOCK:
        _FORWARD_BACKUP_CHECKED_PATHS.clear()


def _supports_fsync_kwarg(fn: object) -> bool:
    try:
        sig = inspect.signature(fn)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    return "fsync" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


class _Publisher:
    """Serializes writes to one state file and drops superseded snapshots.

    Payloads are built under their store's lock and written outside it, so two
    mutations can reach the disk out of order: the older writer wins the race
    to os.replace and the newer mutation is lost, reappearing missing after a
    restart. Each payload carries the version it was built at, and a write that
    is no longer the newest is dropped instead of applied.

    The counter and the write mutex are separate on purpose. ``reserve()`` is
    called while a store lock is held, so it must never wait on disk I/O.
    """

    __slots__ = (
        "_name",
        "_path_getter",
        "_fsync",
        "_counter_lock",
        "_write_lock",
        "_version",
        "_written",
        "_failed",
        "_on_commit",
    )

    def __init__(self, name: str, path_getter, *, fsync: bool = False, on_commit=None) -> None:
        self._on_commit = on_commit
        self._name = name
        self._path_getter = path_getter
        self._fsync = bool(fsync)
        self._counter_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._version = 0
        self._written = 0
        self._failed = 0

    def reserve(self) -> int:
        """Take the next version. Cheap; safe to call under a store lock."""
        with self._counter_lock:
            self._version += 1
            return self._version

    def publish(self, version: int, payload) -> bool:
        """Write ``payload`` unless a newer snapshot already landed."""
        with self._write_lock:
            with self._counter_lock:
                if version <= self._written:
                    logger.debug(
                        "state_write_superseded store=%s version=%d written=%d",
                        self._name,
                        version,
                        self._written,
                    )
                    return False
            path = self._path_getter()
            if self._fsync and _supports_fsync_kwarg(_atomic_write_json):
                ok = _atomic_write_json(path, payload, fsync=True)
            else:
                ok = _atomic_write_json(path, payload)
            if ok:
                _record_write_success(path)
                with self._counter_lock:
                    if version > self._written:
                        self._written = version
                # Update rollback state before another write can succeed or fail.
                # Do not take a store lock while holding the counter lock.
                if self._on_commit is not None:
                    self._on_commit(version, payload)
            else:
                with self._counter_lock:
                    self._failed = max(self._failed, version)
            return ok

    def needs_retry(self) -> bool:
        """Only an unsuccessful write newer than the last commit needs repair."""
        with self._counter_lock:
            return self._failed > self._written

    def superseded(self, version: int) -> bool:
        """Whether a successful newer snapshot made ``version`` unnecessary."""
        with self._counter_lock:
            return version <= self._written


_QUEUE_PUBLISHER = _Publisher("queue", lambda: _state_path(QUEUE_STATE_FILE))
_HISTORY_PUBLISHER = _Publisher("history", lambda: _state_path(HISTORY_STATE_FILE))
_SESSION_PUBLISHER = _Publisher("session", lambda: _state_path(SESSION_STATE_FILE))


def _is_safe_thumb_filename(fn: str) -> bool:
    if not fn:
        return False
    if "/" in fn or "\\" in fn or ".." in fn:
        return False
    if len(fn) > 200:
        return False
    return re.fullmatch(r"[A-Za-z0-9_.-]+", fn) is not None


def _sanitize_thumb_for_persist(item: dict):
    """Return a safe thumbnail reference to persist (or None)."""
    try:
        th = (item or {}).get("thumbnail")
    except Exception:
        return None
    return _sanitize_thumb_ref(th)


_SENSITIVE_THUMB_QUERY_KEYS = frozenset(
    {"api_key", "apikey", "x-emby-token", "x-mediabrowser-token", "x-plex-token"}
)


def _strip_sensitive_thumb_query(th: str) -> str:
    try:
        parsed = urlsplit(th)
    except Exception:
        return th
    if not parsed.query:
        return th
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    filtered = [(k, v) for k, v in pairs if str(k).strip().lower() not in _SENSITIVE_THUMB_QUERY_KEYS]
    if len(filtered) == len(pairs):
        return th
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(filtered), parsed.fragment)
    )


def _sanitize_thumb_ref(th: object) -> str | None:
    """Return a safe thumbnail URL/path reference for persisted state."""
    if not th:
        return None
    th = str(th)

    if th.startswith("http://") or th.startswith("https://"):
        return _strip_sensitive_thumb_query(th)

    if th.startswith("/thumbs/"):
        fn = th[len("/thumbs/") :]
        return f"/thumbs/{fn}" if _is_safe_thumb_filename(fn) else None

    if th.startswith("/plex/artwork/"):
        asset_id = th[len("/plex/artwork/") :]
        if len(asset_id) <= 4096 and re.fullmatch(r"[A-Za-z0-9_-]+", asset_id):
            return f"/plex/artwork/{asset_id}"
        return None

    if th.startswith("/browse/artwork/"):
        rest = th[len("/browse/artwork/") :]
        server_part, sep, query_part = rest.partition("?")
        if (
            len(th) <= 4096
            and server_part
            and ".." not in server_part
            and re.fullmatch(r"[A-Za-z0-9_.%~-]+", server_part)
            and (
                not sep
                or (
                    query_part
                    and "#" not in query_part
                    and re.fullmatch(r"[A-Za-z0-9_./%=&+:~-]+", query_part)
                )
            )
        ):
            return th
        return None

    # bare filename -> normalize
    return f"/thumbs/{th}" if _is_safe_thumb_filename(th) else None


_JELLYFIN_USER_ID_RE = re.compile(
    r"\A(?:[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z",
    re.IGNORECASE,
)


def _normalize_jellyfin_controlling_user_id(value: object) -> str:
    """Allow only server GUID user IDs to be persisted — never tokens or usernames."""
    raw = str(value or "").strip()
    return raw if _JELLYFIN_USER_ID_RE.match(raw) else ""


def _persistable_queue_item(item: dict) -> dict | None:
    """Normalize a queue entry for disk persistence."""
    if not isinstance(item, dict):
        return None
    u = item.get("url")
    if not isinstance(u, str) or not u.strip():
        return None
    url = u.strip()
    provider = (
        item.get("provider")
        if isinstance(item.get("provider"), str) and str(item.get("provider")).strip()
        else provider_from_url(url)
    )
    iptv_source_id = str(item.get("iptv_source_id") or "").strip()
    iptv_channel_id = str(item.get("iptv_channel_id") or "").strip()
    jf_item_id = str(item.get("jellyfin_item_id") or "").strip()
    browse_server_id = str(item.get("browse_server_id") or "").strip()
    is_external_jf = browse_server_id.lower() == "external"
    provider_norm = str(provider).strip().lower()
    persisted_url = url
    if provider_norm == "iptv" and iptv_source_id and iptv_channel_id:
        # IPTV stream URLs can contain path or query credentials. Persist only
        # opaque catalog references; player.play_item resolves them at use time.
        persisted_url = build_iptv_sentinel_url(iptv_source_id, iptv_channel_id)
    elif provider_norm == "plex" and str(item.get("plex_item_id") or "").strip():
        persisted_url = build_plex_sentinel_url()
    elif provider_norm in ("jellyfin", "emby") and jf_item_id and not is_external_jf:
        # Jellyfin/Emby playback URLs contain api_key and single-use PlaySessionId
        # parameters. Persist a sentinel reference and resolve JIT before playback.
        persisted_url = build_jellyfin_sentinel_url(
            jf_item_id,
            server_id=browse_server_id,
            media_source_id=str(item.get("jellyfin_media_source_id") or "").strip(),
        )
    is_jf_sentinel = is_sentinel_media_url(persisted_url) == "jellyfin"
    fallback_title = (
        "IPTV channel"
        if provider_norm == "iptv"
        else (persisted_url if persisted_url != url else url)
    )
    out: dict[str, object] = {
        "url": persisted_url,
        "title": (
            item.get("title")
            if isinstance(item.get("title"), str) and str(item.get("title")).strip()
            else fallback_title
        ),
        "provider": provider,
    }

    queue_id = queue_item_id(item)
    if queue_id:
        out[QUEUE_ITEM_ID_KEY] = queue_id
    for key in (
        "channel",
        "subtitle",
        "history_id",
        "jellyfin_item_id",
        "jellyfin_media_source_id",
        "jellyfin_stream_mode",
        "jellyfin_stream_reason",
        "browse_server_id",
        "browse_server_type",
        "series_name",
        "type",
        "audio_language",
        "subtitle_language",
        "jellyfin_audio_language",
        "jellyfin_subtitle_language",
        "iptv_source_id",
        "iptv_channel_id",
        "plex_item_id",
        "plex_part_id",
        "plex_audio_id",
        "plex_subtitle_id",
        "plex_server_machine_id",
        "plex_stream_mode",
        "plex_container",
        "plex_video_codec",
        "plex_audio_codec",
    ):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()

    for key in ("jellyfin_audio_stream_index", "jellyfin_subtitle_stream_index"):
        val = item.get(key)
        if val is not None and str(val).strip() != "":
            out[key] = str(val).strip()

    jf_controlling_uid = _normalize_jellyfin_controlling_user_id(
        item.get("jellyfin_controlling_user_id")
    )
    if jf_controlling_uid:
        out["jellyfin_controlling_user_id"] = jf_controlling_uid

    for key in ("season_number", "episode_number", "year", "plex_video_height"):
        val = item.get(key)
        if val is None:
            continue
        try:
            out[key] = int(val)
        except Exception:
            pass

    rp = item.get("resume_pos")
    if rp is not None:
        try:
            rp_f = float(rp)
            if rp_f >= 0:
                out["resume_pos"] = rp_f
        except Exception:
            pass

    duration_value = item.get("duration_sec")
    if duration_value is not None:
        try:
            duration_f = float(duration_value)
            if duration_f > 0:
                out["duration_sec"] = duration_f
        except Exception:
            pass

    if not is_jf_sentinel:
        play_session_val = item.get("jellyfin_play_session_id")
        if isinstance(play_session_val, str) and play_session_val.strip():
            out["jellyfin_play_session_id"] = play_session_val.strip()

    resolved_source = str(item.get("_resolved_source_url") or "").strip()
    resolved_stream = str(item.get("_resolved_stream") or "").strip()
    if persisted_url == url and not is_jf_sentinel and resolved_source == url and resolved_stream:
        out["_resolved_source_url"] = resolved_source
        out["_resolved_stream"] = resolved_stream
        resolved_audio = str(item.get("_resolved_audio") or "").strip()
        if resolved_audio:
            out["_resolved_audio"] = resolved_audio
        try:
            resolved_at = float(item.get("_resolved_at") or 0.0)
        except Exception:
            resolved_at = 0.0
        if resolved_at > 0.0:
            out["_resolved_at"] = resolved_at

    if item.get("_relaytv_interrupt_preserved") is True:
        out["_relaytv_interrupt_preserved"] = True
        try:
            preserved_at = int(item.get("_relaytv_interrupt_preserved_at") or 0)
        except Exception:
            preserved_at = 0
        if preserved_at >= 0:
            out["_relaytv_interrupt_preserved_at"] = preserved_at

    thumb = _sanitize_thumb_for_persist(item)
    if thumb:
        out["thumbnail"] = thumb
    thumb_local = _sanitize_thumb_ref(item.get("thumbnail_local"))
    if thumb_local:
        out["thumbnail_local"] = thumb_local

    return out


def _load_persisted_queue_item(item: dict) -> dict | None:
    """Normalize a persisted queue entry from disk (legacy + rich formats)."""
    out = _persistable_queue_item(item)
    if not isinstance(out, dict):
        return None
    from .thumb_cache import sync_local_thumbnail

    sync_local_thumbnail(out)
    queue_item_id(out, create=True)
    return out


def _persistable_history_item(item: dict) -> dict | None:
    """Normalize a history entry for disk persistence."""
    base = _persistable_queue_item(item)
    if not isinstance(base, dict):
        return None

    out = dict(base)
    # Queue identity belongs to one queued instance, not to the media's
    # history/now-playing identity.
    out.pop(QUEUE_ITEM_ID_KEY, None)
    # Preserve authenticated URLs for replay after restart. State files are
    # private (0600); public payloads redact credentials at serialization time.
    ts = item.get("ts")
    if ts is not None:
        try:
            out["ts"] = int(ts)
        except Exception:
            pass
    mode = item.get("mode")
    if isinstance(mode, str) and mode.strip():
        out["mode"] = mode.strip()
    history_id = item.get("history_id")
    if isinstance(history_id, str) and history_id.strip():
        out["history_id"] = history_id.strip()
    for key in ("duration_sec",):
        value = item.get(key)
        if value is None:
            continue
        try:
            parsed = float(value)
            if parsed > 0:
                out[key] = parsed
        except Exception:
            pass
    if item.get("completed") is True:
        out["completed"] = True
    return out


def _load_persisted_history_item(item: dict) -> dict | None:
    """Normalize a persisted history entry from disk."""
    out = _persistable_history_item(item)
    if not isinstance(out, dict):
        return None
    from .thumb_cache import sync_local_thumbnail

    # Legacy history predates playback IDs. Give each row its own identity
    # before any client renders it. The next ordinary save persists the ID.
    if not out.get("history_id"):
        out["history_id"] = uuid.uuid4().hex
    sync_local_thumbnail(out)
    return out


# =========================
# Queue + Smart behavior
# =========================

QUEUE_ITEM_ID_KEY = "_relaytv_queue_id"
_QUEUE_REVISION = 0
_QUEUE_MUTATION_LOCAL = threading.local()


class _QueueMutationScope:
    """Track structural mutations owned by one synchronous queue operation."""

    def __init__(self) -> None:
        self.mutations = 0
        self._previous = None

    def __enter__(self):
        self._previous = getattr(_QUEUE_MUTATION_LOCAL, "owner", None)
        _QUEUE_MUTATION_LOCAL.owner = self
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        _QUEUE_MUTATION_LOCAL.owner = self._previous


def queue_mutation_scope() -> _QueueMutationScope:
    """Return a scope whose same-thread mutations can be excluded from races."""
    return _QueueMutationScope()


def _advance_queue_revision() -> None:
    global _QUEUE_REVISION
    _QUEUE_REVISION += 1
    owner = getattr(_QUEUE_MUTATION_LOCAL, "owner", None)
    if isinstance(owner, _QueueMutationScope):
        owner.mutations += 1


class _RevisionedQueue(list):
    """List that records every structural queue decision, including no-ops.

    A clear issued while a play-now request temporarily holds the only queue
    item still matters: the list is already empty, but that newer decision
    must prevent the failed play from restoring the item.
    """

    def __init__(self, values=()):
        super().__init__(self._prepare(values, ()))

    @staticmethod
    def _prepare(values, existing):
        """Assign instance ids before entries become visible to any reader.

        Writers hold QUEUE_LOCK. Preserve ids on existing entries and clone
        repeated instances, including insertion ahead of an existing copy.
        """
        seen = {queue_item_id(item) for item in existing}
        prepared = []
        for item in values:
            if isinstance(item, dict):
                item_id = queue_item_id(item, create=True)
                if item_id in seen:
                    item = dict(item)
                    item.pop(QUEUE_ITEM_ID_KEY, None)
                    item_id = queue_item_id(item, create=True)
                seen.add(item_id)
            prepared.append(item)
        return prepared

    def __setitem__(self, key, value):
        remaining = list(self)
        del remaining[key]
        value = (
            self._prepare(value, remaining)
            if isinstance(key, slice)
            else self._prepare([value], remaining)[0]
        )
        super().__setitem__(key, value)
        _advance_queue_revision()

    def __delitem__(self, key):
        super().__delitem__(key)
        _advance_queue_revision()

    def __iadd__(self, value):
        self.extend(value)
        return self

    def __imul__(self, value):
        self[:] = list(self) * value
        return self

    def append(self, value) -> None:
        super().append(self._prepare([value], self)[0])
        _advance_queue_revision()

    def clear(self) -> None:
        super().clear()
        _advance_queue_revision()

    def extend(self, values) -> None:
        super().extend(self._prepare(values, self))
        _advance_queue_revision()

    def insert(self, index, value) -> None:
        super().insert(index, self._prepare([value], self)[0])
        _advance_queue_revision()

    def pop(self, index=-1):
        value = super().pop(index)
        _advance_queue_revision()
        return value

    def remove(self, value) -> None:
        super().remove(value)
        _advance_queue_revision()

    def reverse(self) -> None:
        super().reverse()
        _advance_queue_revision()

    def sort(self, *args, **kwargs) -> None:
        super().sort(*args, **kwargs)
        _advance_queue_revision()


def queue_revision() -> int:
    """Return the structural queue revision. Read while ``QUEUE_LOCK`` is held."""
    return _QUEUE_REVISION


def queue_item_id(item: object, *, create: bool = False) -> str:
    """Return an item's opaque queue-instance id, creating it when requested."""
    if not isinstance(item, dict):
        return ""
    current = str(item.get(QUEUE_ITEM_ID_KEY) or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{32}", current):
        return current
    if not create:
        return ""
    current = uuid.uuid4().hex
    item[QUEUE_ITEM_ID_KEY] = current
    return current


def ensure_queue_item_ids(items: list[object]) -> None:
    """Give every dictionary queue entry a stable opaque instance id in place."""
    seen: dict[str, object] = {}
    for index, original in enumerate(items):
        item = original
        queue_id = queue_item_id(item, create=True)
        if not queue_id or queue_id not in seen:
            if queue_id:
                seen[queue_id] = item
            continue
        if item is seen[queue_id]:
            # The same dictionary was appended twice. Give the later queue
            # instance its own container so the ids can actually differ.
            item = dict(item)
            items[index] = item
        item.pop(QUEUE_ITEM_ID_KEY, None)
        queue_id = queue_item_id(item, create=True)
        seen[queue_id] = item


QUEUE: list[dict] = _RevisionedQueue()  # each item: {"url":..., "title":..., "provider":...}
QUEUE_LOCK = threading.Lock()
NOW_PLAYING: dict | None = (
    None  # {"input","url","title","provider","stream","audio","started","mode"}
)

# Lightweight session state (Phase 1 UX)
SESSION_STATE: str = "idle"  # idle|playing|paused|closed
SESSION_POSITION: float | None = None  # last known position (sec) for resume
SESSION_PAUSE_REASON: str | None = None  # user|tv_standby|input_changed

# In-memory fences. A control or media publication retires queued external
# commands. The second counter also retires samples across pause changes.
SESSION_CONTROL_REVISION = 0
SESSION_PAUSE_REVISION = 0

# Explicit playback runtime-state diagnostics.
PLAYBACK_RUNTIME_STATE: str = "idle"  # idle|buffering|playing|paused|closed|degraded
PLAYBACK_RUNTIME_STATE_REASON: str = "startup_default"
PLAYBACK_RUNTIME_PREVIOUS_STATE: str = ""
PLAYBACK_RUNTIME_PREVIOUS_REASON: str = ""
PLAYBACK_RUNTIME_STATE_SINCE_UNIX: float = time.time()
PLAYBACK_RUNTIME_LAST_TRANSITION_UNIX: float = PLAYBACK_RUNTIME_STATE_SINCE_UNIX
PLAYBACK_RUNTIME_LAST_FAILURE_CLASS: str = ""
PLAYBACK_RUNTIME_LAST_FAILURE_UNIX: float = 0.0
PLAYBACK_RUNTIME_LAST_RECOVERY_ACTION: str = ""
PLAYBACK_RUNTIME_LAST_RECOVERY_UNIX: float = 0.0

# Explicit overlay delivery-state diagnostics (runtime-only; not persisted).
_OVERLAY_DELIVERY_LOCK = threading.Lock()
OVERLAY_DELIVERY_STATE: str = (
    "disconnected"  # headless|disconnected|connected|displaying|stale|retrying|draining
)
OVERLAY_DELIVERY_STATE_REASON: str = "startup_default"
OVERLAY_DELIVERY_PREVIOUS_STATE: str = ""
OVERLAY_DELIVERY_PREVIOUS_REASON: str = ""
OVERLAY_DELIVERY_STATE_SINCE_UNIX: float = time.time()
OVERLAY_DELIVERY_LAST_TRANSITION_UNIX: float = OVERLAY_DELIVERY_STATE_SINCE_UNIX
OVERLAY_DELIVERY_LAST_FAILURE_CLASS: str = ""
OVERLAY_DELIVERY_LAST_FAILURE_UNIX: float = 0.0
OVERLAY_DELIVERY_LAST_RECOVERY_ACTION: str = ""
OVERLAY_DELIVERY_LAST_RECOVERY_UNIX: float = 0.0
OVERLAY_DELIVERY_LAST_CLIENT_EVENT: str = ""
OVERLAY_DELIVERY_LAST_CLIENT_REASON: str = ""
OVERLAY_DELIVERY_LAST_CLIENT_EVENT_UNIX: float = 0.0

TV_STATE_LOCK = threading.Lock()
TV_STATE: dict = {
    "active_source_phys_addr": None,
    "tv_power_status": None,
    "last_event_ts": 0,
    "last_event": None,
    "control_method": "cec-client",
    "confidence": {
        "active_source_phys_addr": 0.0,
        "tv_power_status": 0.0,
    },
}


# History entries (most recent first)
HISTORY: list[dict] = []
HISTORY_LOCK = threading.Lock()

ADVANCE_LOCK = threading.Lock()
AUTO_NEXT_SUPPRESS_UNTIL = 0.0  # epoch seconds; auto-next ignored until this time


def _persist_queue_payload(payload: dict, version: int | None = None) -> bool:
    envelope = (
        payload
        if isinstance(payload, dict)
        and payload.get("schema_version") == QUEUE_SCHEMA_VERSION
        and isinstance(payload.get("queue"), list)
        else migrate_queue_v0_to_v1(payload if isinstance(payload, (dict, list)) else [])
    )
    if "saved_at" not in envelope:
        envelope = {**envelope, "saved_at": int(time.time())}
    return _QUEUE_PUBLISHER.publish(
        _QUEUE_PUBLISHER.reserve() if version is None else version, envelope
    )


def _persist_history_payload(payload: dict, version: int | None = None) -> bool:
    envelope = (
        payload
        if isinstance(payload, dict)
        and payload.get("schema_version") == HISTORY_SCHEMA_VERSION
        and isinstance(payload.get("history"), list)
        else migrate_history_v0_to_v1(payload if isinstance(payload, (dict, list)) else [])
    )
    if "saved_at" not in envelope:
        envelope = {**envelope, "saved_at": int(time.time())}
    return _HISTORY_PUBLISHER.publish(
        _HISTORY_PUBLISHER.reserve() if version is None else version, envelope
    )


def _persist_session_payload(payload: dict, version: int | None = None) -> bool:
    envelope = (
        payload
        if isinstance(payload, dict)
        and payload.get("schema_version") == SESSION_SCHEMA_VERSION
        and not (isinstance(payload.get("session"), dict) and "session_state" not in payload)
        else migrate_session_v0_to_v1(payload if isinstance(payload, dict) else {})
    )
    return _SESSION_PUBLISHER.publish(
        _SESSION_PUBLISHER.reserve() if version is None else version, envelope
    )


SESSION_LOCK = threading.RLock()


def _session_payload() -> dict:
    """Build the session snapshot. Caller must hold SESSION_LOCK."""
    now_snap = copy.deepcopy(NOW_PLAYING) if isinstance(NOW_PLAYING, dict) else NOW_PLAYING
    persisted_now = now_snap
    if isinstance(now_snap, dict):
        now_provider = str(now_snap.get("provider") or "").strip().lower()
        has_jf_item_id = bool(str(now_snap.get("jellyfin_item_id") or "").strip())
        is_external_jf = (
            str(now_snap.get("browse_server_id") or "").strip().lower() == "external"
        )
        if now_provider == "iptv" or (
            now_provider in ("jellyfin", "emby") and has_jf_item_id and not is_external_jf
        ):
            # Do not duplicate credential-bearing stream URLs or PlaySessionId tokens
            # into session JSON. Opaque catalog references resolve again on resume.
            persisted_now = _persistable_history_item(now_snap)
            if isinstance(persisted_now, dict):
                persisted_now = copy.deepcopy(persisted_now)
                if now_snap.get("closed") is True:
                    persisted_now["closed"] = True
                if now_snap.get("closed_at") is not None:
                    persisted_now["closed_at"] = now_snap.get("closed_at")
        elif "jellyfin_controlling_user_id" in now_snap:
            clean_uid = _normalize_jellyfin_controlling_user_id(
                persisted_now.get("jellyfin_controlling_user_id")
            )
            if clean_uid:
                persisted_now["jellyfin_controlling_user_id"] = clean_uid
            else:
                persisted_now.pop("jellyfin_controlling_user_id", None)
    return {
        "session_state": SESSION_STATE,
        "pause_reason": SESSION_PAUSE_REASON,
        "session_position": SESSION_POSITION,
        "now_playing": persisted_now,
        "playback_runtime": {
            "state": PLAYBACK_RUNTIME_STATE,
            "reason": PLAYBACK_RUNTIME_STATE_REASON,
            "previous_state": PLAYBACK_RUNTIME_PREVIOUS_STATE,
            "previous_reason": PLAYBACK_RUNTIME_PREVIOUS_REASON,
            "state_since_unix": PLAYBACK_RUNTIME_STATE_SINCE_UNIX,
            "last_transition_unix": PLAYBACK_RUNTIME_LAST_TRANSITION_UNIX,
            "last_failure_class": PLAYBACK_RUNTIME_LAST_FAILURE_CLASS,
            "last_failure_unix": PLAYBACK_RUNTIME_LAST_FAILURE_UNIX,
            "last_recovery_action": PLAYBACK_RUNTIME_LAST_RECOVERY_ACTION,
            "last_recovery_unix": PLAYBACK_RUNTIME_LAST_RECOVERY_UNIX,
        },
        "saved_at": int(time.time()),
    }


def reserve_session_snapshot() -> tuple[dict, int]:
    with SESSION_LOCK:
        return _session_payload(), _SESSION_PUBLISHER.reserve()


def session_needs_retry() -> bool:
    return _SESSION_PUBLISHER.needs_retry()


def persist_session(snapshot: tuple[dict, int] | None = None) -> bool:
    return _persist_session_payload(*(snapshot or reserve_session_snapshot()))


_SESSION_UNSET = object()


def update_session(
    *,
    session_state=_SESSION_UNSET,
    pause_reason=_SESSION_UNSET,
    session_position=_SESSION_UNSET,
    now_playing=_SESSION_UNSET,
    new_control: bool = False,
    persist: bool = True,
) -> bool:
    """Apply several session fields as one mutation and persist once.

    The individual setters each mutated a global and then wrote the *whole*
    composite payload, so a caller changing three fields wrote three times and
    the first two were snapshots of a state that never conceptually existed —
    now_playing set while session_state still said idle, and so on. A restart
    landing between them restored one of those intermediate combinations.
    """
    global SESSION_STATE, SESSION_PAUSE_REASON, SESSION_POSITION, NOW_PLAYING
    global SESSION_CONTROL_REVISION, SESSION_PAUSE_REVISION
    with SESSION_LOCK:
        changed = False
        if session_state is not _SESSION_UNSET and session_state != SESSION_STATE:
            SESSION_STATE = session_state
            changed = True
        if pause_reason is not _SESSION_UNSET and pause_reason != SESSION_PAUSE_REASON:
            SESSION_PAUSE_REASON = pause_reason
            changed = True
        if new_control or (changed and SESSION_STATE in ("closed", "idle")):
            SESSION_CONTROL_REVISION += 1
        if new_control or changed:
            SESSION_PAUSE_REVISION += 1
        if session_position is not _SESSION_UNSET and session_position != SESSION_POSITION:
            SESSION_POSITION = session_position
            changed = True
        if now_playing is not _SESSION_UNSET:
            if (isinstance(now_playing, dict) and now_playing is NOW_PLAYING) or (
                now_playing != NOW_PLAYING
            ):
                NOW_PLAYING = now_playing
                changed = True
        if not persist or not changed:
            return True
        version = _SESSION_PUBLISHER.reserve()
        payload = _session_payload()
    # Disk work happens outside the lock; the version keeps ordering correct.
    return _persist_session_payload(payload, version)


def _persist_queue() -> bool:
    """Persist current queue to disk (safe to call anywhere)."""
    with QUEUE_LOCK:
        # Reserve inside the lock so the version orders with the snapshot it
        # describes; the write itself happens outside, so no state lock is
        # ever held across disk I/O.
        version = _QUEUE_PUBLISHER.reserve()
        ensure_queue_item_ids(QUEUE)
        snapshot = [dict(it) if isinstance(it, dict) else it for it in QUEUE]
    queue = [item for it in snapshot if isinstance(item := _persistable_queue_item(it), dict)]
    payload = wrap_queue_envelope(queue, saved_at=int(time.time()))
    return _persist_queue_payload(payload, version)


def reserve_history_snapshot() -> tuple[list, int]:
    with HISTORY_LOCK:
        version = _HISTORY_PUBLISHER.reserve()
        return [dict(it) if isinstance(it, dict) else it for it in HISTORY], version


def _persist_history(snapshot: tuple[list, int] | None = None) -> bool:
    entries, version = snapshot or reserve_history_snapshot()
    history = [item for it in entries if isinstance(item := _persistable_history_item(it), dict)]
    payload = wrap_history_envelope(history, saved_at=int(time.time()))
    return _persist_history_payload(payload, version)


def _history_add(entry: dict, *, persist: bool = True) -> None:
    with HISTORY_LOCK:
        HISTORY.insert(0, entry)
        if HISTORY_LIMIT > 0 and len(HISTORY) > HISTORY_LIMIT:
            del HISTORY[HISTORY_LIMIT:]
    if persist:
        _persist_history()


def _history_update(history_id: str, updates: dict, *, persist: bool = True) -> bool:
    """Update one persisted history entry by its playback instance id."""
    key = str(history_id or "").strip()
    if not key or not isinstance(updates, dict):
        return False
    changed = False
    with HISTORY_LOCK:
        for entry in HISTORY:
            if str(entry.get("history_id") or "").strip() != key:
                continue
            # A completed entry intentionally retains its 00:00 position.
            if entry.get("completed") is True and updates.get("completed") is not False:
                updates = {
                    k: v for k, v in updates.items() if k not in ("resume_pos", "duration_sec")
                }
            for field, value in updates.items():
                if entry.get(field) != value:
                    entry[field] = value
                    changed = True
            break
    if changed and persist:
        _persist_history()
    return changed


def _history_contains(history_id: str) -> bool:
    key = str(history_id or "").strip()
    if not key:
        return False
    with HISTORY_LOCK:
        return any(str(entry.get("history_id") or "").strip() == key for entry in HISTORY)


def _load_persisted_state() -> None:
    """Load queue/history from disk (best-effort)."""
    qpath = _state_path(QUEUE_STATE_FILE)
    hpath = _state_path(HISTORY_STATE_FILE)

    qdecoded = _load_store_envelope("queue", qpath)
    if qdecoded is not None and isinstance(qdecoded.payload, list):
        with QUEUE_LOCK:
            loaded = []
            for it in qdecoded.payload:
                if not isinstance(it, dict):
                    continue
                normalized = _load_persisted_queue_item(it)
                if isinstance(normalized, dict):
                    loaded.append(normalized)
            ensure_queue_item_ids(loaded)
            QUEUE[:] = loaded

    hdecoded = _load_store_envelope("history", hpath)
    if hdecoded is not None and isinstance(hdecoded.payload, list):
        with HISTORY_LOCK:
            loaded_h = []
            for it in hdecoded.payload:
                if not isinstance(it, dict):
                    continue
                normalized = _load_persisted_history_item(it)
                if isinstance(normalized, dict):
                    loaded_h.append(normalized)
            HISTORY[:] = loaded_h[: max(0, HISTORY_LIMIT) or len(loaded_h)]


def _load_persisted_session() -> None:
    """Load persisted close/resume session state (best-effort)."""
    global SESSION_STATE, SESSION_POSITION, NOW_PLAYING, SESSION_PAUSE_REASON
    global PLAYBACK_RUNTIME_STATE, PLAYBACK_RUNTIME_STATE_REASON
    global PLAYBACK_RUNTIME_PREVIOUS_STATE, PLAYBACK_RUNTIME_PREVIOUS_REASON
    global PLAYBACK_RUNTIME_STATE_SINCE_UNIX, PLAYBACK_RUNTIME_LAST_TRANSITION_UNIX
    global PLAYBACK_RUNTIME_LAST_FAILURE_CLASS, PLAYBACK_RUNTIME_LAST_FAILURE_UNIX
    global PLAYBACK_RUNTIME_LAST_RECOVERY_ACTION, PLAYBACK_RUNTIME_LAST_RECOVERY_UNIX
    spath = _state_path(SESSION_STATE_FILE)
    sdecoded = _load_store_envelope("session", spath)
    if sdecoded is None or not isinstance(sdecoded.payload, dict):
        return
    sdata = sdecoded.payload
    try:
        np = sdata.get("now_playing")
        prepared_np: dict | None = None
        if isinstance(np, dict):
            from .thumb_cache import sync_local_thumbnail

            prepared_np = dict(np)
            if "jellyfin_controlling_user_id" in prepared_np:
                clean_uid = _normalize_jellyfin_controlling_user_id(
                    prepared_np.get("jellyfin_controlling_user_id")
                )
                if clean_uid:
                    prepared_np["jellyfin_controlling_user_id"] = clean_uid
                else:
                    prepared_np.pop("jellyfin_controlling_user_id", None)
            sync_local_thumbnail(prepared_np)

        with SESSION_LOCK:
            ss = sdata.get("session_state")
            if isinstance(ss, str) and ss:
                SESSION_STATE = ss
            pr = sdata.get("pause_reason")
            SESSION_PAUSE_REASON = pr if isinstance(pr, str) and pr else None
            sp = sdata.get("session_position")
            SESSION_POSITION = float(sp) if sp is not None else None
            NOW_PLAYING = prepared_np
            pr = sdata.get("playback_runtime")
            if isinstance(pr, dict):
                state_val = pr.get("state")
                if isinstance(state_val, str) and state_val.strip():
                    PLAYBACK_RUNTIME_STATE = state_val.strip()
                reason_val = pr.get("reason")
                if isinstance(reason_val, str):
                    PLAYBACK_RUNTIME_STATE_REASON = reason_val.strip()
                prev_state_val = pr.get("previous_state")
                if isinstance(prev_state_val, str):
                    PLAYBACK_RUNTIME_PREVIOUS_STATE = prev_state_val.strip()
                prev_reason_val = pr.get("previous_reason")
                if isinstance(prev_reason_val, str):
                    PLAYBACK_RUNTIME_PREVIOUS_REASON = prev_reason_val.strip()
                try:
                    PLAYBACK_RUNTIME_STATE_SINCE_UNIX = float(
                        pr.get("state_since_unix") or PLAYBACK_RUNTIME_STATE_SINCE_UNIX
                    )
                except Exception:
                    pass
                try:
                    PLAYBACK_RUNTIME_LAST_TRANSITION_UNIX = float(
                        pr.get("last_transition_unix") or PLAYBACK_RUNTIME_LAST_TRANSITION_UNIX
                    )
                except Exception:
                    pass
                failure_class_val = pr.get("last_failure_class")
                if isinstance(failure_class_val, str):
                    PLAYBACK_RUNTIME_LAST_FAILURE_CLASS = failure_class_val.strip()
                try:
                    PLAYBACK_RUNTIME_LAST_FAILURE_UNIX = float(
                        pr.get("last_failure_unix") or PLAYBACK_RUNTIME_LAST_FAILURE_UNIX
                    )
                except Exception:
                    pass
                recovery_action_val = pr.get("last_recovery_action")
                if isinstance(recovery_action_val, str):
                    PLAYBACK_RUNTIME_LAST_RECOVERY_ACTION = recovery_action_val.strip()
                try:
                    PLAYBACK_RUNTIME_LAST_RECOVERY_UNIX = float(
                        pr.get("last_recovery_unix") or PLAYBACK_RUNTIME_LAST_RECOVERY_UNIX
                    )
                except Exception:
                    pass
    except Exception:
        pass


def persist_queue_payload(payload: dict) -> bool:
    """Persist the current queue, retaining the legacy caller signature.

    Callers historically built ``payload`` under ``QUEUE_LOCK`` and published
    it later. A newer mutation could land between those steps, after which the
    stale payload received the newest version and won on disk. Re-snapshotting
    here couples the version to the current queue under one lock. ``payload``
    remains accepted so existing internal call sites and companion test hooks
    do not need an atomic migration.
    """
    del payload
    return _persist_queue()


def persist_history_payload(payload: dict) -> None:
    return _persist_history_payload(payload)


def persist_queue() -> bool:
    return _persist_queue()


def persist_history(snapshot: tuple[list, int] | None = None) -> bool:
    return _persist_history(snapshot)


def set_session_state(val: str) -> None:
    update_session(session_state=val)


def set_pause_reason(reason: str | None) -> None:
    update_session(pause_reason=reason)


def get_pause_reason() -> str | None:
    with SESSION_LOCK:
        return SESSION_PAUSE_REASON


def set_session_position(pos: float | None) -> None:
    update_session(session_position=pos)


def set_now_playing(now: dict | None, *, persist: bool = True) -> None:
    update_session(now_playing=now, persist=persist)


def get_now_playing() -> dict | None:
    with SESSION_LOCK:
        return copy.deepcopy(NOW_PLAYING) if isinstance(NOW_PLAYING, dict) else NOW_PLAYING


def _playback_runtime_state_info_locked(now_val: float) -> dict:
    since = float(PLAYBACK_RUNTIME_STATE_SINCE_UNIX or 0.0)
    last_transition = float(PLAYBACK_RUNTIME_LAST_TRANSITION_UNIX or since or now_val)
    return {
        "playback_runtime_state": PLAYBACK_RUNTIME_STATE,
        "playback_runtime_state_reason": PLAYBACK_RUNTIME_STATE_REASON,
        "playback_runtime_previous_state": PLAYBACK_RUNTIME_PREVIOUS_STATE,
        "playback_runtime_previous_reason": PLAYBACK_RUNTIME_PREVIOUS_REASON,
        "playback_runtime_state_since_unix": since,
        "playback_runtime_last_transition_unix": last_transition,
        "playback_runtime_time_in_state_sec": max(0.0, round(now_val - since, 3)),
        "playback_runtime_last_failure_class": PLAYBACK_RUNTIME_LAST_FAILURE_CLASS,
        "playback_runtime_last_failure_unix": float(PLAYBACK_RUNTIME_LAST_FAILURE_UNIX or 0.0),
        "playback_runtime_last_recovery_action": PLAYBACK_RUNTIME_LAST_RECOVERY_ACTION,
        "playback_runtime_last_recovery_unix": float(PLAYBACK_RUNTIME_LAST_RECOVERY_UNIX or 0.0),
    }


def update_playback_runtime_state(next_state: str, reason: str = "") -> dict:
    global PLAYBACK_RUNTIME_STATE, PLAYBACK_RUNTIME_STATE_REASON
    global PLAYBACK_RUNTIME_PREVIOUS_STATE, PLAYBACK_RUNTIME_PREVIOUS_REASON
    global PLAYBACK_RUNTIME_STATE_SINCE_UNIX, PLAYBACK_RUNTIME_LAST_TRANSITION_UNIX
    global PLAYBACK_RUNTIME_LAST_FAILURE_CLASS, PLAYBACK_RUNTIME_LAST_FAILURE_UNIX
    global PLAYBACK_RUNTIME_LAST_RECOVERY_ACTION, PLAYBACK_RUNTIME_LAST_RECOVERY_UNIX

    state_val = str(next_state or "idle").strip().lower() or "idle"
    reason_val = str(reason or "").strip().lower()
    now_ts = time.time()
    with SESSION_LOCK:
        previous_state = PLAYBACK_RUNTIME_STATE
        changed = (
            state_val != PLAYBACK_RUNTIME_STATE or reason_val != PLAYBACK_RUNTIME_STATE_REASON
        )
        if changed:
            PLAYBACK_RUNTIME_PREVIOUS_STATE = PLAYBACK_RUNTIME_STATE
            PLAYBACK_RUNTIME_PREVIOUS_REASON = PLAYBACK_RUNTIME_STATE_REASON
            PLAYBACK_RUNTIME_STATE = state_val
            PLAYBACK_RUNTIME_STATE_REASON = reason_val
            PLAYBACK_RUNTIME_STATE_SINCE_UNIX = now_ts
            PLAYBACK_RUNTIME_LAST_TRANSITION_UNIX = now_ts
            if state_val == "degraded":
                PLAYBACK_RUNTIME_LAST_FAILURE_CLASS = reason_val or "degraded"
                PLAYBACK_RUNTIME_LAST_FAILURE_UNIX = now_ts
            elif previous_state == "degraded" and state_val != "degraded":
                PLAYBACK_RUNTIME_LAST_RECOVERY_ACTION = reason_val or f"recovered_to_{state_val}"
                PLAYBACK_RUNTIME_LAST_RECOVERY_UNIX = now_ts
            elif previous_state == "buffering" and state_val in ("playing", "paused"):
                PLAYBACK_RUNTIME_LAST_RECOVERY_ACTION = reason_val or f"buffering_to_{state_val}"
                PLAYBACK_RUNTIME_LAST_RECOVERY_UNIX = now_ts
        info = _playback_runtime_state_info_locked(now_ts)
    if changed:
        persist_session()
    return info


def get_playback_runtime_state_info(*, now_ts: float | None = None) -> dict:
    now_val = float(now_ts if now_ts is not None else time.time())
    with SESSION_LOCK:
        return _playback_runtime_state_info_locked(now_val)


def _overlay_delivery_state_info_locked(now_val: float) -> dict:
    since = float(OVERLAY_DELIVERY_STATE_SINCE_UNIX or 0.0)
    last_transition = float(OVERLAY_DELIVERY_LAST_TRANSITION_UNIX or since or now_val)
    last_client_event_unix = float(OVERLAY_DELIVERY_LAST_CLIENT_EVENT_UNIX or 0.0)
    return {
        "overlay_delivery_state": OVERLAY_DELIVERY_STATE,
        "overlay_delivery_reason": OVERLAY_DELIVERY_STATE_REASON,
        "overlay_delivery_previous_state": OVERLAY_DELIVERY_PREVIOUS_STATE,
        "overlay_delivery_previous_reason": OVERLAY_DELIVERY_PREVIOUS_REASON,
        "overlay_delivery_state_since_unix": since,
        "overlay_delivery_last_transition_unix": last_transition,
        "overlay_delivery_time_in_state_sec": max(0.0, round(now_val - since, 3)),
        "overlay_delivery_last_failure_class": OVERLAY_DELIVERY_LAST_FAILURE_CLASS,
        "overlay_delivery_last_failure_unix": float(OVERLAY_DELIVERY_LAST_FAILURE_UNIX or 0.0),
        "overlay_delivery_last_recovery_action": OVERLAY_DELIVERY_LAST_RECOVERY_ACTION,
        "overlay_delivery_last_recovery_unix": float(OVERLAY_DELIVERY_LAST_RECOVERY_UNIX or 0.0),
        "overlay_delivery_last_client_event": OVERLAY_DELIVERY_LAST_CLIENT_EVENT,
        "overlay_delivery_last_client_reason": OVERLAY_DELIVERY_LAST_CLIENT_REASON,
        "overlay_delivery_last_client_event_unix": last_client_event_unix,
        "overlay_delivery_last_client_event_age_sec": (
            max(0.0, round(now_val - last_client_event_unix, 3))
            if last_client_event_unix > 0.0
            else None
        ),
    }


def update_overlay_delivery_state(
    next_state: str,
    reason: str = "",
    *,
    client_event: str | None = None,
    client_reason: str | None = None,
) -> dict:
    global OVERLAY_DELIVERY_STATE, OVERLAY_DELIVERY_STATE_REASON
    global OVERLAY_DELIVERY_PREVIOUS_STATE, OVERLAY_DELIVERY_PREVIOUS_REASON
    global OVERLAY_DELIVERY_STATE_SINCE_UNIX, OVERLAY_DELIVERY_LAST_TRANSITION_UNIX
    global OVERLAY_DELIVERY_LAST_FAILURE_CLASS, OVERLAY_DELIVERY_LAST_FAILURE_UNIX
    global OVERLAY_DELIVERY_LAST_RECOVERY_ACTION, OVERLAY_DELIVERY_LAST_RECOVERY_UNIX
    global OVERLAY_DELIVERY_LAST_CLIENT_EVENT, OVERLAY_DELIVERY_LAST_CLIENT_REASON
    global OVERLAY_DELIVERY_LAST_CLIENT_EVENT_UNIX

    state_val = str(next_state or "disconnected").strip().lower() or "disconnected"
    reason_val = str(reason or "").strip().lower()
    event_val = str(client_event or "").strip().lower()
    client_reason_val = str(client_reason or reason_val).strip().lower()
    now_ts = time.time()
    with _OVERLAY_DELIVERY_LOCK:
        previous_state = OVERLAY_DELIVERY_STATE
        changed = (
            state_val != OVERLAY_DELIVERY_STATE or reason_val != OVERLAY_DELIVERY_STATE_REASON
        )
        if changed:
            OVERLAY_DELIVERY_PREVIOUS_STATE = OVERLAY_DELIVERY_STATE
            OVERLAY_DELIVERY_PREVIOUS_REASON = OVERLAY_DELIVERY_STATE_REASON
            OVERLAY_DELIVERY_STATE = state_val
            OVERLAY_DELIVERY_STATE_REASON = reason_val
            OVERLAY_DELIVERY_STATE_SINCE_UNIX = now_ts
            OVERLAY_DELIVERY_LAST_TRANSITION_UNIX = now_ts
            if state_val in ("headless", "disconnected", "stale", "retrying"):
                OVERLAY_DELIVERY_LAST_FAILURE_CLASS = reason_val or state_val
                OVERLAY_DELIVERY_LAST_FAILURE_UNIX = now_ts
            elif previous_state in ("headless", "disconnected", "stale", "retrying") and state_val in (
                "connected",
                "displaying",
                "draining",
            ):
                OVERLAY_DELIVERY_LAST_RECOVERY_ACTION = (
                    reason_val or f"overlay_recovered_to_{state_val}"
                )
                OVERLAY_DELIVERY_LAST_RECOVERY_UNIX = now_ts
        if event_val or client_reason is not None:
            OVERLAY_DELIVERY_LAST_CLIENT_EVENT = event_val
            OVERLAY_DELIVERY_LAST_CLIENT_REASON = client_reason_val
            OVERLAY_DELIVERY_LAST_CLIENT_EVENT_UNIX = now_ts
        return _overlay_delivery_state_info_locked(now_ts)


def get_overlay_delivery_state_info(*, now_ts: float | None = None) -> dict:
    now_val = float(now_ts if now_ts is not None else time.time())
    with _OVERLAY_DELIVERY_LOCK:
        return _overlay_delivery_state_info_locked(now_val)


def update_tv_state(
    *,
    invalidate_source: bool = False,
    invalidate_power: bool = False,
    received_ns: int | None = None,
    **patch,
) -> dict:
    with TV_STATE_LOCK:
        # A monitor line can be waiting on the controller when a write
        # completes. Processing it later does not make it a new report.
        if received_ns is not None and (
            (
                "active_source_phys_addr" in patch
                and received_ns <= TV_STATE.get("source_cutoff_ns", 0)
            )
            or ("tv_power_status" in patch and received_ns <= TV_STATE.get("power_cutoff_ns", 0))
        ):
            return dict(TV_STATE)
        # Keep the last reported values for diagnostics. A command invalidates
        # their authority without pretending the TV acted on it.
        if invalidate_source:
            TV_STATE["source_cutoff_ns"] = monotonic_ns()
            TV_STATE["source_observed_mono"] = None
            TV_STATE["confidence"]["active_source_phys_addr"] = 0.0
        if invalidate_power:
            TV_STATE["power_cutoff_ns"] = monotonic_ns()
            TV_STATE["power_observed_mono"] = None
            TV_STATE["confidence"]["tv_power_status"] = 0.0
        # Repeated identical reports do not supersede a pending shortcut,
        # but a change away and back (or an unconfirmed path) does.
        if (
            invalidate_source
            or invalidate_power
            or patch.get("last_event") == "set_stream_path"
            or any(
                patch.get(key) is not None and patch[key] != TV_STATE.get(key)
                for key in ("active_source_phys_addr", "tv_power_status")
            )
        ):
            TV_STATE["observation_revision"] = TV_STATE.get("observation_revision", 0) + 1
        TV_STATE.update({k: v for k, v in patch.items() if v is not None})
        # Routing traffic must never refresh a power reading (or vice versa).
        observed = time.monotonic()
        if patch.get("active_source_phys_addr") is not None:
            # Preserve the TV's requested path as a playback hint, but
            # never treat an unconfirmed request as a fresh input report.
            known = (
                bool(patch["active_source_phys_addr"])
                and patch.get("last_event") != "set_stream_path"
            )
            TV_STATE["source_observed_mono"] = observed if known else None
            TV_STATE["confidence"]["active_source_phys_addr"] = 0.9 if known else 0.0
        if patch.get("tv_power_status") is not None:
            known = patch["tv_power_status"] not in ("", "unknown")
            TV_STATE["power_observed_mono"] = observed if known else None
            TV_STATE["confidence"]["tv_power_status"] = 0.7 if known else 0.0
        if patch.get("last_event"):
            TV_STATE["last_event_ts"] = int(time.time())
        return dict(TV_STATE)


def get_tv_state(*, blocking: bool = True) -> dict:
    """A nonblocking safety check treats a concurrent observation as unknown."""
    if not TV_STATE_LOCK.acquire(blocking=blocking):
        return {}
    try:
        out = dict(TV_STATE)
        now = time.monotonic()
        power_ts = out.pop("power_observed_mono", None)
        source_ts = out.pop("source_observed_mono", None)
        out["tv_power_age_sec"] = now - power_ts if power_ts is not None else None
        out["active_source_age_sec"] = now - source_ts if source_ts is not None else None
        out["confidence"] = dict(TV_STATE.get("confidence") or {})
        return out
    finally:
        TV_STATE_LOCK.release()


def history_add(entry: dict, *, persist: bool = True) -> None:
    _history_add(entry, persist=persist)


def history_update(history_id: str, updates: dict, *, persist: bool = True) -> bool:
    return _history_update(history_id, updates, persist=persist)


def history_contains(history_id: str) -> bool:
    return _history_contains(history_id)


# =========================
# Settings (persisted)
# =========================

SETTINGS_LOCK = threading.Lock()
SETTINGS: dict = {}


def _default_settings() -> dict:
    default_volume = _normalize_volume(os.getenv("RELAYTV_DEFAULT_VOLUME", "100"))
    device_name = (os.getenv("RELAYTV_DEVICE_NAME") or "RelayTV").strip() or "RelayTV"
    if len(device_name) > 80:
        device_name = device_name[:80].strip() or "RelayTV"
    quality_mode = _normalize_quality_mode(os.getenv("RELAYTV_QUALITY_MODE"))
    quality_cap = _normalize_quality_cap(os.getenv("RELAYTV_QUALITY_CAP"))
    seerr_defaults = seerr_settings_from_env()
    jellyfin_api_key = (os.getenv("RELAYTV_JELLYFIN_API_KEY") or "").strip()
    return {
        "device_name": device_name,
        "locale": _normalize_locale(os.getenv("RELAYTV_LOCALE")),
        "clock_format": _normalize_clock_format(os.getenv("RELAYTV_CLOCK_FORMAT")),
        "video_mode": _normalize_video_mode(os.getenv("RELAYTV_VIDEO_MODE", "auto"), strict=False),
        "drm_connector": _normalize_drm_connector(os.getenv("RELAYTV_DRM_CONNECTOR"), strict=False),
        "drm_mode": _normalize_drm_mode(os.getenv("RELAYTV_DRM_MODE"), strict=False),
        # Empty means "auto-detect" at playback time.
        "audio_device": "",
        "quality_mode": quality_mode,
        "quality_cap": quality_cap,
        "ytdlp_format": _default_ytdlp_format(),
        "youtube_cookies_path": (
            os.getenv("RELAYTV_YTDLP_COOKIES") or os.getenv("YTDLP_COOKIES") or ""
        ).strip(),
        "youtube_use_invidious": _env_bool("USE_INVIDIOUS", False),
        "youtube_invidious_base": _normalize_invidious_base(os.getenv("INVIDIOUS_BASE")),
        "ytdlp_auto_update_enabled": _env_bool("RELAYTV_YTDLP_AUTO_UPDATE", False),
        "audio_lang": _normalize_media_lang_list(
            os.getenv("RELAYTV_AUDIO_LANG"), allow_off=False
        ),
        "sub_lang": _normalize_media_lang_list(os.getenv("RELAYTV_SUB_LANG"), allow_off=True),
        "cec_enabled": _normalize_flag_str_01(
            os.getenv("RELAYTV_CEC") or os.getenv("RELAYTV_CEC_ENABLED") or "0",
            default=False,
        ),
        "tv_takeover_enabled": "1",
        "tv_takeover_mode": "wake_and_switch",
        "tv_poll_interval_sec": 0,
        "tv_idle_standby_min": 0,
        "tv_remote_enabled": "0",
        "tv_remote_mapping": dict(cec_policy.REMOTE_DEFAULT_MAPPING),
        "tv_pause_on_input_change": "1",
        "tv_auto_resume_on_return": "0",
        "volume": default_volume,
        "idle_dashboard_enabled": _env_bool("RELAYTV_IDLE_DASHBOARD_ENABLED", True),
        "idle_notifications_enabled": _env_bool("RELAYTV_IDLE_NOTIFICATIONS_ENABLED", True),
        "idle_qr_enabled": _env_bool("RELAYTV_IDLE_QR_ENABLED", True),
        "idle_qr_size": _normalize_idle_qr_size(os.getenv("RELAYTV_IDLE_QR_SIZE", "168"), 168),
        "idle_panels": _default_idle_panels(),
        "weather": _default_weather_settings(),
        "uploads": _normalize_upload_settings(
            {
                "max_size_gb": os.getenv("RELAYTV_UPLOAD_MAX_SIZE_GB", "5"),
                "retention_hours": os.getenv("RELAYTV_UPLOAD_RETENTION_HOURS", "24"),
            }
        ),
        "jellyfin_enabled": _env_bool("RELAYTV_JELLYFIN_ENABLED", False),
        "jellyfin_server_url": (os.getenv("RELAYTV_JELLYFIN_SERVER_URL") or "").strip(),
        "jellyfin_api_key": jellyfin_api_key,
        "jellyfin_auth_mode": _normalize_jellyfin_auth_mode(
            None, api_key_configured=bool(jellyfin_api_key)
        ),
        "jellyfin_auth_enabled": _env_bool("RELAYTV_JELLYFIN_AUTH_ENABLED", True),
        "jellyfin_username": (os.getenv("RELAYTV_JELLYFIN_USERNAME") or "").strip(),
        "jellyfin_password": (os.getenv("RELAYTV_JELLYFIN_PASSWORD") or "").strip(),
        "jellyfin_user_id": (os.getenv("RELAYTV_JELLYFIN_USER_ID") or "").strip(),
        "jellyfin_audio_lang": _normalize_media_lang_list(
            os.getenv("RELAYTV_JELLYFIN_AUDIO_LANG"), allow_off=False
        ),
        "jellyfin_sub_lang": _normalize_media_lang_list(
            os.getenv("RELAYTV_JELLYFIN_SUB_LANG"), allow_off=True
        ),
        "jellyfin_playback_mode": _normalize_jellyfin_playback_mode(
            os.getenv("RELAYTV_JELLYFIN_PLAYBACK_MODE") or "auto"
        ),
        "jellyfin_cast_watch_attribution": _normalize_jellyfin_cast_watch_attribution(
            os.getenv("RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION")
        ),
        "jellyfin_server_type": _normalize_jellyfin_server_type(
            os.getenv("RELAYTV_JELLYFIN_SERVER_TYPE") or "jellyfin"
        ),
        "iptv_enabled": _env_bool("RELAYTV_IPTV_ENABLED", False),
        "plex_enabled": False,
        "plex_server_machine_id": "",
        "plex_playback_mode": "auto",
        "plex_max_bitrate": 0,
        **seerr_defaults,
    }


_SETTINGS_INFLIGHT = 0
_SETTINGS_MUTATION_VERSION = 0
_SETTINGS_COMMITTED_VERSION = 0
_SETTINGS_BASE_SNAPSHOT: dict | None = None


def _settings_committed(version: int, envelope: dict) -> None:
    global _SETTINGS_COMMITTED_VERSION, _SETTINGS_BASE_SNAPSHOT, _SETTINGS_MUTATION_VERSION
    with SETTINGS_LOCK:
        _SETTINGS_COMMITTED_VERSION = version
        if _SETTINGS_INFLIGHT:
            _SETTINGS_BASE_SNAPSHOT = {k: v for k, v in envelope.items() if k != "schema_version"}
            if version > _SETTINGS_MUTATION_VERSION:
                SETTINGS.clear()
                SETTINGS.update(_SETTINGS_BASE_SNAPSHOT)
                _SETTINGS_MUTATION_VERSION = version


_SETTINGS_PUBLISHER = _Publisher(
    "settings", lambda: _state_path(SETTINGS_STATE_FILE), fsync=True, on_commit=_settings_committed
)


def load_settings() -> None:
    global SETTINGS, _SETTINGS_BASE_SNAPSHOT
    path = _state_path(SETTINGS_STATE_FILE)
    defaults = _default_settings()
    decoded = _load_store_envelope("settings", path)
    if decoded is not None and isinstance(decoded.payload, dict):
        defaults.update({k: v for k, v in decoded.payload.items() if v is not None})
        if (
            "jellyfin_auth_mode" not in decoded.payload
            or decoded.payload.get("jellyfin_auth_mode") is None
        ):
            defaults["jellyfin_auth_mode"] = _normalize_jellyfin_auth_mode(
                None,
                api_key_configured=bool(str(defaults.get("jellyfin_api_key") or "").strip()),
            )
    normalized = _normalize_settings_values(
        defaults,
        ytdlp_format_normalizer=_normalize_ytdlp_format,
        volume_default=_normalize_volume(defaults.get("volume"), 100.0),
    )
    # Preserve any extra non-registry keys loaded from disk if present.
    defaults.update(normalized)
    with SETTINGS_LOCK:
        SETTINGS = defaults
        _SETTINGS_BASE_SNAPSHOT = dict(defaults) if _SETTINGS_INFLIGHT > 0 else None


def persist_settings() -> bool:
    with SETTINGS_LOCK:
        version = _SETTINGS_PUBLISHER.reserve()
        payload = wrap_settings_envelope(dict(SETTINGS))
    return _SETTINGS_PUBLISHER.publish(version, payload)


def get_settings() -> dict:
    with SETTINGS_LOCK:
        settings = dict(SETTINGS)
    if drm_qt.enabled():
        settings["video_mode"] = "drm"
    return settings


def update_settings(patch: dict) -> dict:
    """Update settings with patch dict, persist, return updated."""
    global _SETTINGS_INFLIGHT, _SETTINGS_MUTATION_VERSION
    global _SETTINGS_BASE_SNAPSHOT
    filtered_patch = {
        k: v for k, v in (patch or {}).items() if k in _ALLOWED_SETTING_KEYS
    }
    with SETTINGS_LOCK:
        clean = _normalize_settings_values(
            filtered_patch,
            existing=SETTINGS,
            ytdlp_format_normalizer=_normalize_ytdlp_format,
            volume_default=_normalize_volume(SETTINGS.get("volume"), 100.0),
        )
        if _SETTINGS_INFLIGHT == 0:
            _SETTINGS_BASE_SNAPSHOT = dict(SETTINGS)
        _SETTINGS_INFLIGHT += 1
        SETTINGS.update(clean)
        version = _SETTINGS_PUBLISHER.reserve()
        _SETTINGS_MUTATION_VERSION = version
        payload = dict(SETTINGS)
        envelope = wrap_settings_envelope(payload)

    def _rollback_if_latest() -> None:
        global _SETTINGS_INFLIGHT, _SETTINGS_MUTATION_VERSION, _SETTINGS_BASE_SNAPSHOT
        with SETTINGS_LOCK:
            if _SETTINGS_MUTATION_VERSION == version and _SETTINGS_BASE_SNAPSHOT is not None:
                SETTINGS.clear()
                SETTINGS.update(_SETTINGS_BASE_SNAPSHOT)
                _SETTINGS_MUTATION_VERSION = _SETTINGS_COMMITTED_VERSION
            _SETTINGS_INFLIGHT = max(0, _SETTINGS_INFLIGHT - 1)
            if _SETTINGS_INFLIGHT == 0:
                _SETTINGS_BASE_SNAPSHOT = None

    try:
        published = _SETTINGS_PUBLISHER.publish(version, envelope)
    except BaseException:
        _rollback_if_latest()
        raise

    if published:
        with SETTINGS_LOCK:
            _SETTINGS_INFLIGHT = max(0, _SETTINGS_INFLIGHT - 1)
            if _SETTINGS_INFLIGHT == 0:
                _SETTINGS_BASE_SNAPSHOT = None
        return payload

    if not _SETTINGS_PUBLISHER.superseded(version):
        _rollback_if_latest()
        raise RuntimeError("settings persistence failed")

    with SETTINGS_LOCK:
        _SETTINGS_INFLIGHT = max(0, _SETTINGS_INFLIGHT - 1)
        if _SETTINGS_INFLIGHT == 0:
            _SETTINGS_BASE_SNAPSHOT = None
    # A newer concurrent update may have superseded this response as well as
    # its disk write. Return the state that actually owns memory and disk.
    return get_settings()


def _load_runtime_state() -> None:
    """Load startup state in a deterministic order."""
    _load_persisted_state()
    _load_persisted_session()
    load_settings()


def load_state_from_disk() -> None:
    """Load persisted queue/history/session/settings into memory (best-effort)."""
    # Keep load order explicit: queue/history, resumable session, then runtime settings.
    _load_runtime_state()
