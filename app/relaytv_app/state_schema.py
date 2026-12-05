# SPDX-License-Identifier: GPL-3.0-only
"""Versioned persisted state envelopes, migration table, and recovery guards.

Rollback-safe ``schema_version = 1`` envelopes for RelayTV's primary JSON state:

- ``queue.json``:    ``{"schema_version": 1, "queue": [...], "saved_at": ...}``
- ``history.json``:  ``{"schema_version": 1, "history": [...], "saved_at": ...}``
- ``session.json``:  ``{"schema_version": 1, ...session fields...}``
- ``settings.json``: ``{"schema_version": 1, ...settings fields...}``
- upload ``meta.json`` & ``session.json``: top-level ``"schema_version": 1``
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import tempfile
import time
from typing import Any, Callable

from .config import (
    normalize_drm_connector,
    normalize_drm_mode,
    normalize_video_mode,
)
from .debug import get_logger


logger = get_logger("state_schema")

QUEUE_SCHEMA_VERSION = 1
HISTORY_SCHEMA_VERSION = 1
SESSION_SCHEMA_VERSION = 1
SETTINGS_SCHEMA_VERSION = 1
UPLOAD_META_SCHEMA_VERSION = 1
UPLOAD_SESSION_SCHEMA_VERSION = 1

CURRENT_SCHEMA_VERSIONS: dict[str, int] = {
    "queue": QUEUE_SCHEMA_VERSION,
    "history": HISTORY_SCHEMA_VERSION,
    "session": SESSION_SCHEMA_VERSION,
    "settings": SETTINGS_SCHEMA_VERSION,
    "upload_meta": UPLOAD_META_SCHEMA_VERSION,
    "upload_session": UPLOAD_SESSION_SCHEMA_VERSION,
}

MAX_CORRUPT_QUARANTINE_FILES = 3

DEFAULT_VIDEO_SETTINGS: dict[str, str] = {
    "video_mode": "auto",
    "drm_connector": "",
    "drm_mode": "",
}

_SESSION_TOP_LEVEL_KEYS = frozenset(
    {
        "session_state",
        "pause_reason",
        "session_position",
        "now_playing",
        "playback_runtime",
        "saved_at",
    }
)


class StateSchemaError(ValueError):
    """Raised when a persisted state payload does not match its expected structure."""


@dataclass(frozen=True)
class DecodedEnvelope:
    """Result of decoding and migrating a persisted JSON state payload."""

    store: str
    source_version: int
    target_version: int
    migrated: bool
    forward_version: bool
    envelope: dict[str, Any]
    payload: Any


def _is_valid_schema_version(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# =========================
# Envelope builders (v1)
# =========================


def wrap_queue_envelope(
    items: list[dict[str, Any]],
    *,
    saved_at: int | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": QUEUE_SCHEMA_VERSION,
        "queue": list(items),
        "saved_at": int(time.time() if saved_at is None else saved_at),
    }


def wrap_history_envelope(
    items: list[dict[str, Any]],
    *,
    saved_at: int | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": HISTORY_SCHEMA_VERSION,
        "history": list(items),
        "saved_at": int(time.time() if saved_at is None else saved_at),
    }


def wrap_session_envelope(session: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"schema_version": SESSION_SCHEMA_VERSION}
    for k, v in dict(session).items():
        if k != "schema_version":
            out[k] = v
    return out


def wrap_settings_envelope(settings: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"schema_version": SETTINGS_SCHEMA_VERSION}
    for k, v in dict(settings).items():
        if k != "schema_version":
            out[k] = v
    return out


def wrap_upload_meta_envelope(meta: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in dict(meta).items() if k != "schema_version"}
    out["schema_version"] = UPLOAD_META_SCHEMA_VERSION
    return out


def wrap_upload_session_envelope(session: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in dict(session).items() if k != "schema_version"}
    out["schema_version"] = UPLOAD_SESSION_SCHEMA_VERSION
    return out


# =========================
# Pure v0 -> v1 migrations
# =========================


def migrate_queue_v0_to_v1(raw: Any) -> dict[str, Any]:
    """Upgrade legacy v0 queue payloads (bare list or ``{"queue": [...]}``) to v1."""
    saved_at: int | None = None
    if isinstance(raw, list):
        items = list(raw)
    elif isinstance(raw, dict):
        if "items" in raw:
            if not isinstance(raw["items"], list):
                raise StateSchemaError("v0 queue 'items' must be a list")
            items = list(raw["items"])
        elif "queue" in raw:
            if not isinstance(raw["queue"], list):
                raise StateSchemaError("v0 queue 'queue' must be a list")
            items = list(raw["queue"])
        elif not raw:
            items = []
        else:
            raise StateSchemaError("v0 queue dict missing 'queue' or 'items' list")
        if raw.get("saved_at") is not None:
            try:
                saved_at = int(raw["saved_at"])
            except Exception:
                saved_at = None
    else:
        raise StateSchemaError(f"v0 queue root must be list or dict, got {type(raw).__name__}")

    envelope: dict[str, Any] = {
        "schema_version": QUEUE_SCHEMA_VERSION,
        "queue": items,
    }
    if saved_at is not None:
        envelope["saved_at"] = saved_at
    return envelope


def migrate_history_v0_to_v1(raw: Any) -> dict[str, Any]:
    """Upgrade legacy v0 history payloads (bare list or ``{"history": [...]}``) to v1."""
    saved_at: int | None = None
    if isinstance(raw, list):
        items = list(raw)
    elif isinstance(raw, dict):
        if "history" in raw:
            if not isinstance(raw["history"], list):
                raise StateSchemaError("v0 history 'history' must be a list")
            items = list(raw["history"])
        elif "items" in raw:
            if not isinstance(raw["items"], list):
                raise StateSchemaError("v0 history 'items' must be a list")
            items = list(raw["items"])
        elif not raw:
            items = []
        else:
            raise StateSchemaError("v0 history dict missing 'history' or 'items' list")
        if raw.get("saved_at") is not None:
            try:
                saved_at = int(raw["saved_at"])
            except Exception:
                saved_at = None
    else:
        raise StateSchemaError(f"v0 history root must be list or dict, got {type(raw).__name__}")

    envelope: dict[str, Any] = {
        "schema_version": HISTORY_SCHEMA_VERSION,
        "history": items,
    }
    if saved_at is not None:
        envelope["saved_at"] = saved_at
    return envelope


def migrate_session_v0_to_v1(raw: Any) -> dict[str, Any]:
    """Upgrade legacy v0 bare-dict session payloads to rollback-safe flat v1."""
    if not isinstance(raw, dict):
        raise StateSchemaError(f"v0 session root must be dict, got {type(raw).__name__}")
    if (
        isinstance(raw.get("session"), dict)
        and not any(key in raw for key in _SESSION_TOP_LEVEL_KEYS)
    ):
        session_body = dict(raw["session"])
    else:
        session_body = {k: v for k, v in raw.items() if k != "schema_version"}
    return wrap_session_envelope(session_body)


def migrate_settings_v0_to_v1(raw: Any) -> dict[str, Any]:
    """Upgrade legacy v0 bare-dict settings payloads to rollback-safe flat v1.

    Translates ``seerr_shared_requests_enabled`` -> ``seerr_request_mode`` when
    absent. Leaves absent ``jellyfin_auth_mode`` unset so ``state.load_settings()``
    infers it *after* merging environment defaults (matching v0.13.2 precedence).
    """
    if not isinstance(raw, dict):
        raise StateSchemaError(f"v0 settings root must be dict, got {type(raw).__name__}")
    if len(raw) == 1 and isinstance(raw.get("settings"), dict):
        settings_body = dict(raw["settings"])
    else:
        settings_body = {k: v for k, v in raw.items() if k != "schema_version"}

    if (
        "seerr_request_mode" not in settings_body or settings_body.get("seerr_request_mode") is None
    ) and "seerr_shared_requests_enabled" in settings_body:
        settings_body["seerr_request_mode"] = (
            "shared_admin"
            if bool(settings_body.get("seerr_shared_requests_enabled"))
            else "disabled"
        )
    if "video_mode" in settings_body and settings_body.get("video_mode") is not None:
        settings_body["video_mode"] = normalize_video_mode(
            settings_body.get("video_mode"), strict=False
        )
    if "drm_connector" in settings_body and settings_body.get("drm_connector") is not None:
        settings_body["drm_connector"] = normalize_drm_connector(
            settings_body.get("drm_connector"), strict=False
        )
    if "drm_mode" in settings_body and settings_body.get("drm_mode") is not None:
        settings_body["drm_mode"] = normalize_drm_mode(settings_body.get("drm_mode"), strict=False)

    return wrap_settings_envelope(settings_body)


def migrate_upload_meta_v0_to_v1(raw: Any) -> dict[str, Any]:
    """Upgrade unversioned upload ``meta.json`` dicts to v1."""
    if not isinstance(raw, dict):
        raise StateSchemaError(f"v0 upload_meta root must be dict, got {type(raw).__name__}")
    return wrap_upload_meta_envelope(raw)


def migrate_upload_session_v0_to_v1(raw: Any) -> dict[str, Any]:
    """Upgrade unversioned upload ``session.json`` dicts to v1."""
    if not isinstance(raw, dict):
        raise StateSchemaError(f"v0 upload_session root must be dict, got {type(raw).__name__}")
    return wrap_upload_session_envelope(raw)


MigrationFn = Callable[[Any], dict[str, Any]]

MIGRATION_TABLE: dict[str, dict[int, MigrationFn]] = {
    "queue": {0: migrate_queue_v0_to_v1},
    "history": {0: migrate_history_v0_to_v1},
    "session": {0: migrate_session_v0_to_v1},
    "settings": {0: migrate_settings_v0_to_v1},
    "upload_meta": {0: migrate_upload_meta_v0_to_v1},
    "upload_session": {0: migrate_upload_session_v0_to_v1},
}


def _extract_payload(store: str, doc: dict[str, Any], *, forward_version: bool) -> Any:
    if store in ("queue", "history"):
        primary_key = "queue" if store == "queue" else "history"
        primary = doc.get(primary_key)
        if isinstance(primary, list):
            return primary
        items = doc.get("items")
        if isinstance(items, list):
            return items
        if forward_version:
            return []
        raise StateSchemaError(f"v1 {store} envelope missing '{primary_key}' or 'items' list")

    if store == "session":
        body = doc.get("session")
        if isinstance(body, dict) and not any(key in doc for key in _SESSION_TOP_LEVEL_KEYS):
            return dict(body)
        if (
            "session" in doc
            and not isinstance(body, dict)
            and not any(key in doc for key in _SESSION_TOP_LEVEL_KEYS)
            and not forward_version
        ):
            raise StateSchemaError("v1 session envelope has non-dict 'session'")
        return {k: v for k, v in doc.items() if k != "schema_version"}

    if store == "settings":
        non_version_keys = [k for k in doc if k != "schema_version"]
        if non_version_keys == ["settings"]:
            body = doc.get("settings")
            if isinstance(body, dict):
                out_settings = dict(body)
            elif not forward_version:
                raise StateSchemaError("v1 settings envelope has non-dict 'settings'")
            else:
                out_settings = {}
        else:
            out_settings = {k: v for k, v in doc.items() if k != "schema_version"}
        if "video_mode" in out_settings and out_settings.get("video_mode") is not None:
            out_settings["video_mode"] = normalize_video_mode(
                out_settings.get("video_mode"), strict=False
            )
        if "drm_connector" in out_settings and out_settings.get("drm_connector") is not None:
            out_settings["drm_connector"] = normalize_drm_connector(
                out_settings.get("drm_connector"), strict=False
            )
        if "drm_mode" in out_settings and out_settings.get("drm_mode") is not None:
            out_settings["drm_mode"] = normalize_drm_mode(
                out_settings.get("drm_mode"), strict=False
            )
        return out_settings

    if store in ("upload_meta", "upload_session"):
        return {k: v for k, v in doc.items() if k != "schema_version"}

    raise StateSchemaError(f"unknown state store: {store}")


def decode_state_envelope(store: str, raw: Any) -> DecodedEnvelope:
    """Decode and deterministically migrate ``raw`` for ``store``.

    - Bare lists or bare dicts without ``schema_version`` are classified as v0
      and upgraded through ``MIGRATION_TABLE``.
    - Payloads with ``schema_version > CURRENT_SCHEMA_VERSIONS[store]`` are
      preserved best-effort with ``forward_version=True``.
    - Invalid root types, non-integer ``schema_version``, or malformed v1
      envelopes raise ``StateSchemaError``.
    """
    if store not in CURRENT_SCHEMA_VERSIONS:
        raise StateSchemaError(f"unknown state store: {store}")
    target_version = CURRENT_SCHEMA_VERSIONS[store]

    if isinstance(raw, dict) and "schema_version" in raw:
        raw_version = raw["schema_version"]
        if not _is_valid_schema_version(raw_version):
            raise StateSchemaError(f"invalid schema_version={raw_version!r} for {store}")
        source_version = int(raw_version)
    else:
        source_version = 0

    if source_version > target_version:
        assert isinstance(raw, dict)
        payload = _extract_payload(store, raw, forward_version=True)
        return DecodedEnvelope(
            store=store,
            source_version=source_version,
            target_version=target_version,
            migrated=False,
            forward_version=True,
            envelope=dict(raw),
            payload=payload,
        )

    current_doc: Any = raw
    version = source_version
    migrated = False
    store_migrations = MIGRATION_TABLE.get(store, {})
    while version < target_version:
        step = store_migrations.get(version)
        if step is None:
            raise StateSchemaError(f"missing migration step for {store} from v{version}")
        current_doc = step(current_doc)
        if not isinstance(current_doc, dict) or current_doc.get("schema_version") != version + 1:
            raise StateSchemaError(
                f"migration step for {store} from v{version} produced invalid envelope"
            )
        version += 1
        migrated = True

    if not isinstance(current_doc, dict):
        raise StateSchemaError(f"{store} v{target_version} envelope must be a dict")
    payload = _extract_payload(store, current_doc, forward_version=False)
    return DecodedEnvelope(
        store=store,
        source_version=source_version,
        target_version=target_version,
        migrated=migrated,
        forward_version=False,
        envelope=current_doc,
        payload=payload,
    )


# =========================
# Quarantine & Downgrade Backup Guards
# =========================


def _atomic_write_raw_bytes(target_path: str, raw_bytes: bytes, *, mode: int = 0o600) -> bool:
    """Atomically write ``raw_bytes`` to ``target_path`` with ``mode`` permissions."""
    directory = os.path.dirname(target_path) or "."
    basename = os.path.basename(target_path) or "state"
    tmp = None
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{basename}.", suffix=".tmp", dir=directory)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.chmod(tmp, mode)
        os.replace(tmp, target_path)
        tmp = None
        return True
    except Exception as exc:
        logger.warning("state_backup_write_failed path=%s error=%s", target_path, exc)
        return False
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:
                pass


def _prune_corrupt_quarantines(path: str, *, max_backups: int) -> None:
    if max_backups < 1:
        return
    directory = os.path.dirname(path) or "."
    prefix = f"{os.path.basename(path)}.corrupt-"
    try:
        entries = [
            name
            for name in os.listdir(directory)
            if name.startswith(prefix) and not name.endswith(".tmp")
        ]
    except OSError:
        return
    if len(entries) <= max_backups:
        return

    def _sort_key(filename: str) -> tuple[int, str]:
        suffix = filename[len(prefix) :]
        try:
            return (int(suffix), filename)
        except ValueError:
            return (-1, filename)

    entries.sort(key=_sort_key)
    for stale in entries[: len(entries) - max_backups]:
        try:
            os.unlink(os.path.join(directory, stale))
        except OSError:
            pass


def quarantine_corrupt_file(
    path: str,
    *,
    reason: str = "invalid_json",
    max_backups: int = MAX_CORRUPT_QUARANTINE_FILES,
) -> str | None:
    """Atomically copy a non-empty unreadable/malformed state file to ``<path>.corrupt-<ts>``.

    Writes with mode ``0600`` and prunes older quarantine copies for the same
    file so at most ``max_backups`` (default 3) remain. Returns the quarantine
    path on success, or ``None`` if the file does not exist, is empty, or could
    not be copied.
    """
    try:
        with open(path, "rb") as fh:
            raw_bytes = fh.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("state_corrupt_read_failed path=%s error=%s", path, exc)
        return None

    if not raw_bytes:
        return None

    ts_ms = int(time.time() * 1000)
    directory = os.path.dirname(path) or "."
    prefix = f"{os.path.basename(path)}.corrupt-"
    try:
        for existing in os.listdir(directory):
            if existing.startswith(prefix) and not existing.endswith(".tmp"):
                try:
                    ts_ms = max(ts_ms, int(existing[len(prefix) :]) + 1)
                except ValueError:
                    pass
    except OSError:
        pass
    quarantine_path = f"{path}.corrupt-{ts_ms}"
    while os.path.exists(quarantine_path):
        ts_ms += 1
        quarantine_path = f"{path}.corrupt-{ts_ms}"

    if not _atomic_write_raw_bytes(quarantine_path, raw_bytes, mode=0o600):
        return None

    _prune_corrupt_quarantines(path, max_backups=max_backups)
    logger.warning(
        "state_corrupt_quarantined path=%s quarantine=%s reason=%s",
        path,
        quarantine_path,
        reason,
    )
    return quarantine_path


def backup_forward_version_file(
    path: str,
    *,
    supported_version: int,
) -> tuple[int, str] | None:
    """Before overwriting a higher-version file on disk, write a one-time ``.v<N>.bak`` (``0600``).

    Returns ``(existing_version, backup_path)`` if the file currently on disk
    carries ``schema_version > supported_version``, or ``None`` otherwise.
    """
    try:
        with open(path, "rb") as fh:
            raw_bytes = fh.read()
    except OSError:
        return None

    if not raw_bytes:
        return None

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None

    if not isinstance(parsed, dict) or "schema_version" not in parsed:
        return None

    existing_version = parsed.get("schema_version")
    if not _is_valid_schema_version(existing_version) or int(existing_version) <= supported_version:
        return None

    version_num = int(existing_version)
    backup_path = f"{path}.v{version_num}.bak"
    if not os.path.exists(backup_path):
        if _atomic_write_raw_bytes(backup_path, raw_bytes, mode=0o600):
            logger.warning(
                "state_forward_version_backup path=%s backup=%s schema_version=%d supported=%d",
                path,
                backup_path,
                version_num,
                supported_version,
            )
    return (version_num, backup_path)
