# SPDX-License-Identifier: GPL-3.0-only
"""Jellyfin product service (docs/ARCHITECTURE.md).

Product-level Jellyfin behavior extracted from the routes package: payload
parsing and normalization, stream URL construction, direct/transcode policy,
playable item resolution, track preference handling, and stopped/progress
payload creation. `jellyfin_receiver` stays the transport/session/catalog
adapter; the routes modules keep HTTP guards, request models, ack shaping,
and UI events.

This module must never import the routes package. Playback transitions go
through `playback_service`; mpv control goes through `player`.
"""

from __future__ import annotations

import inspect
import os
import re
import threading
import time
from contextlib import contextmanager

from fastapi import HTTPException

from typing import Any, Callable, Literal, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .. import (
    media_identity,
    playback_service,
    player,
    resolver,
    state,
    url_boundary,
    video_profile,
)
from ..config import (
    media_lang_aliases,
    media_lang_match_rank,
    media_lang_matches,
    normalize_jellyfin_cast_watch_attribution,
    normalize_media_lang_list,
    parse_media_lang_priority,
    runtime_config,
)
from ..debug import get_logger
from ..thumb_cache import attach_local_thumbnail
from ..track_normalization import subtitle_state, track_id
from . import jellyfin_receiver

logger = get_logger("jellyfin")

_EXTERNAL_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")
_EXTERNAL_MEDIA_TYPES = {"movie": "movie", "tv": "series"}
_EXTERNAL_PLAY_COMMANDS = {
    "play_now": "PlayNow",
    "play_next": "PlayNext",
    "play_last": "PlayLast",
}


CommandSource = Literal["server_ws", "seerr_caller", "http_api"]
_VALID_COMMAND_SOURCES = frozenset({"server_ws", "seerr_caller", "http_api"})

USER_WATCH_PROGRESS_MIN_INTERVAL_SEC = 30.0
_USER_WATCH_SYNC_LOCK = threading.Lock()
_USER_WATCH_STOP_SEQ = 0
_STOPPED_USER_WATCH_TARGETS: dict[tuple[str, str, str], int] = {}
_STOPPED_USER_WATCH_MAX_ENTRIES = 64
_USER_WATCH_SYNC_STATE: dict[str, object] = {
    "user_id": "",
    "item_id": "",
    "play_session_id": "",
    "last_progress_mono": 0.0,
    "last_is_paused": None,
    "last_pos_ticks": None,
    "wrote_nonzero_position": False,
}

_OUTBOUND_REPORT_STATE_LOCK = threading.Lock()
_OUTBOUND_REPORT_COND = threading.Condition(threading.Lock())
_OUTBOUND_NEXT_TICKET = 0
_OUTBOUND_SERVING_TICKET = 1
_OUTBOUND_ABANDONED_TICKETS: set[int] = set()
_OUTBOUND_REPORT_SEQ = 0
_OUTBOUND_STOPPED_SEQ = 0
_OUTBOUND_STOPPED_INTENT: int | None = None
_OUTBOUND_STOPPED_TARGET: tuple[str, str] | None = None
_ACTIVE_PROGRESS_HINT_SEQ = threading.local()
_UNSET = object()


def cast_watch_attribution_mode() -> str:
    raw = runtime_config.snapshot().raw("RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION")
    if raw is None:
        try:
            raw = (state.get_settings() if hasattr(state, "get_settings") else {}).get(
                "jellyfin_cast_watch_attribution"
            )
        except Exception:
            raw = None
    return normalize_jellyfin_cast_watch_attribution(raw)


def _watch_attribution_user_id(
    now: dict | None, *, server_status: dict | None = None
) -> str:
    if not isinstance(now, dict):
        return ""
    uid = str(now.get("jellyfin_controlling_user_id") or "").strip()
    if not jellyfin_receiver.is_server_user_id(uid):
        return ""
    item_id = str(now.get("jellyfin_item_id") or "").strip()
    if not item_id:
        return ""
    if cast_watch_attribution_mode() != "initiating_user":
        return ""
    st = (
        server_status
        if isinstance(server_status, dict)
        else jellyfin_receiver.attribution_runtime_state()
    )
    if st.get("auth_mode") != "shared_api_key" or not st.get("api_key_configured"):
        return ""
    configured_url = _active_configured_server_url(st)
    if _origin_tuple(configured_url) is None:
        return ""
    if not _belongs_to_primary_jellyfin(
        now,
        configured_server_url=configured_url,
        require_configured_origin=True,
    ):
        return ""
    return uid


def active_cast_user_attributed(server_status: dict | None = None) -> bool:
    """True when active primary-server playback is attributed to an initiating user."""
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if not _watch_attribution_user_id(now, server_status=server_status):
        return False
    try:
        return bool(player.is_playing())
    except Exception:
        return False


def _authorize_command_user_id(
    raw_user_id: object,
    *,
    command_source: str,
    server_status: dict | None,
) -> str:
    """Authorize ``ControllingUserId`` strictly by internal command provenance.

    - ``server_ws`` & ``seerr_caller``: accept only valid server user IDs
      verified active on the server via ``verify_server_user_active``.
    - ``http_api``: reject/ignore arbitrary overrides unless matching the already-
      configured local ``catalog_user_id`` (``preferred`` or ``authenticated``).
    """
    uid = str(raw_user_id or "").strip()
    if not uid:
        return ""
    source = str(command_source or "http_api").strip().lower()
    if source not in _VALID_COMMAND_SOURCES:
        source = "http_api"
    if not jellyfin_receiver.is_server_user_id(uid):
        logger.warning(
            "jellyfin_cast_user_rejected source=%s reason=invalid_user_id",
            source,
        )
        return ""
    if source in ("server_ws", "seerr_caller"):
        if not jellyfin_receiver.verify_server_user_active(uid):
            logger.warning(
                "jellyfin_cast_user_rejected source=%s reason=user_inactive_or_unverified",
                source,
            )
            return ""
        return uid
    st = server_status if isinstance(server_status, dict) else {}
    uid_norm = uid.replace("-", "").lower()
    for candidate in (
        str(st.get("catalog_user_id") or "").strip(),
        str(st.get("auth_user_id") or "").strip(),
    ):
        if (
            candidate
            and jellyfin_receiver.is_server_user_id(candidate)
            and candidate.replace("-", "").lower() == uid_norm
        ):
            return candidate
    logger.warning("jellyfin_cast_user_rejected source=http_api reason=unauthorized_override")
    return ""


def _user_watch_target_key(
    user_id: str, item_id: str, play_session_id: str = ""
) -> tuple[str, str, str]:
    return (
        str(user_id or "").strip().replace("-", "").lower(),
        canonical_item_id(item_id),
        str(play_session_id or "").strip(),
    )


def _current_playback_intent_safe() -> int | None:
    try:
        intent = player.current_playback_intent()
    except Exception:
        return None
    if isinstance(intent, bool) or not isinstance(intent, int):
        return None
    return intent


def _claim_outbound_ticket() -> int:
    global _OUTBOUND_NEXT_TICKET
    with _OUTBOUND_REPORT_COND:
        _OUTBOUND_NEXT_TICKET += 1
        return _OUTBOUND_NEXT_TICKET


def _advance_outbound_ticket_locked() -> None:
    global _OUTBOUND_SERVING_TICKET
    _OUTBOUND_SERVING_TICKET += 1
    while _OUTBOUND_SERVING_TICKET in _OUTBOUND_ABANDONED_TICKETS:
        _OUTBOUND_ABANDONED_TICKETS.discard(_OUTBOUND_SERVING_TICKET)
        _OUTBOUND_SERVING_TICKET += 1
    _OUTBOUND_REPORT_COND.notify_all()


def _abandon_outbound_ticket(ticket: int) -> None:
    with _OUTBOUND_REPORT_COND:
        if ticket == _OUTBOUND_SERVING_TICKET:
            _advance_outbound_ticket_locked()
        elif ticket > _OUTBOUND_SERVING_TICKET:
            _OUTBOUND_ABANDONED_TICKETS.add(ticket)


@contextmanager
def _outbound_report_turn(ticket: int):
    with _OUTBOUND_REPORT_COND:
        while ticket != _OUTBOUND_SERVING_TICKET:
            _OUTBOUND_REPORT_COND.wait()
    try:
        yield
    finally:
        with _OUTBOUND_REPORT_COND:
            _advance_outbound_ticket_locked()


def _outbound_target_key(
    item_id: object, play_session_id: object = ""
) -> tuple[str, str]:
    return (
        canonical_item_id(item_id),
        str(play_session_id or "").strip(),
    )


def _is_stopped_outbound_target_locked(
    item_id: object,
    play_session_id: object = "",
    current_intent: int | None = None,
) -> bool:
    global _OUTBOUND_STOPPED_INTENT, _OUTBOUND_STOPPED_TARGET
    if _OUTBOUND_STOPPED_SEQ <= 0 or _OUTBOUND_STOPPED_TARGET is None:
        return False
    if (
        _OUTBOUND_STOPPED_INTENT is not None
        and current_intent is not None
        and current_intent != _OUTBOUND_STOPPED_INTENT
    ):
        _OUTBOUND_STOPPED_INTENT = None
        _OUTBOUND_STOPPED_TARGET = None
        return False
    stopped_iid, stopped_psid = _OUTBOUND_STOPPED_TARGET
    cand_iid, cand_psid = _outbound_target_key(item_id, play_session_id)
    if not stopped_iid or cand_iid != stopped_iid:
        return False
    if stopped_psid and cand_psid and stopped_psid != cand_psid:
        return False
    return True


def _outbound_progress_seq_active_locked(seq: int) -> bool:
    return _OUTBOUND_REPORT_SEQ == seq and _OUTBOUND_STOPPED_SEQ < seq


_RECENTLY_DELETED_ENCODINGS: dict[tuple[int | None, str, str], float] = {}
_RECENTLY_DELETED_ENCODINGS_TTL_SEC = 5.0


def _claim_encoding_delete_once(
    generation: int | None, device_id: str, play_session_id: str
) -> bool:
    psid = str(play_session_id or "").strip()
    if not psid:
        return False
    key = (generation, str(device_id or "").strip(), psid)
    now_mono = time.monotonic()
    with _OUTBOUND_REPORT_STATE_LOCK:
        stale = [
            k
            for k, ts in _RECENTLY_DELETED_ENCODINGS.items()
            if (now_mono - ts) >= _RECENTLY_DELETED_ENCODINGS_TTL_SEC
        ]
        for k in stale:
            _RECENTLY_DELETED_ENCODINGS.pop(k, None)
        if key in _RECENTLY_DELETED_ENCODINGS:
            return False
        _RECENTLY_DELETED_ENCODINGS[key] = now_mono
        return True


def _reset_user_watch_sync_state() -> None:
    global _USER_WATCH_STOP_SEQ
    global _OUTBOUND_REPORT_SEQ, _OUTBOUND_STOPPED_SEQ, _OUTBOUND_STOPPED_INTENT, _OUTBOUND_STOPPED_TARGET
    with _USER_WATCH_SYNC_LOCK:
        _USER_WATCH_STOP_SEQ = 0
        _STOPPED_USER_WATCH_TARGETS.clear()
        _USER_WATCH_SYNC_STATE.update(
            {
                "user_id": "",
                "item_id": "",
                "play_session_id": "",
                "last_progress_mono": 0.0,
                "last_is_paused": None,
                "last_pos_ticks": None,
                "wrote_nonzero_position": False,
            }
        )
    with _OUTBOUND_REPORT_STATE_LOCK:
        _OUTBOUND_REPORT_SEQ = 0
        _OUTBOUND_STOPPED_SEQ = 0
        _OUTBOUND_STOPPED_INTENT = None
        _OUTBOUND_STOPPED_TARGET = None
        _RECENTLY_DELETED_ENCODINGS.clear()


def _capture_user_progress_context() -> dict[str, object] | None:
    """Capture ``NOW_PLAYING`` and stop sequence *before* ``/Sessions/Playing/Progress`` blocks."""
    now = dict(state.NOW_PLAYING) if isinstance(state.NOW_PLAYING, dict) else None
    if not isinstance(now, dict):
        return None
    with _USER_WATCH_SYNC_LOCK:
        stop_seq = _USER_WATCH_STOP_SEQ
    return {"now": now, "stop_seq": stop_seq}


def _is_stale_user_watch_progress_locked(
    uid: str,
    item_id: str,
    play_session_id: str,
    *,
    captured_stop_seq: int | None,
) -> bool:
    """Verify the item is still actively playing and has not been stopped or replaced."""
    target_key = _user_watch_target_key(uid, item_id, play_session_id)
    stopped_seq = _STOPPED_USER_WATCH_TARGETS.get(target_key)
    if stopped_seq is not None and (captured_stop_seq is None or stopped_seq > captured_stop_seq):
        return True
    current_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if not isinstance(current_now, dict) or bool(current_now.get("jellyfin_stopped_emitted")):
        return True
    if str(getattr(state, "SESSION_STATE", "") or "").strip().lower() in ("idle", "closed"):
        return True
    try:
        if not bool(player.is_playing()):
            return True
    except Exception:
        return True
    current_item_id = str(current_now.get("jellyfin_item_id") or "").strip()
    if not current_item_id or canonical_item_id(current_item_id) != canonical_item_id(item_id):
        return True
    if play_session_id:
        current_psid = _first_nonempty_str(
            [
                current_now.get("jellyfin_play_session_id"),
                _extract_play_session_id_from_url(str(current_now.get("url") or "")),
            ]
        )
        if current_psid and current_psid != play_session_id:
            return True
    current_uid = str(current_now.get("jellyfin_controlling_user_id") or "").strip()
    if current_uid.replace("-", "").lower() != uid.replace("-", "").lower():
        return True
    return False


def sync_user_watch_start(
    now: dict | None, payload: dict | None
) -> dict[str, object] | None:
    """Initialize per-user watch-state throttle window without duplicate ``/PlayingItems`` calls."""
    uid = _watch_attribution_user_id(now)
    if not uid or not isinstance(now, dict):
        return None
    item_id = _first_nonempty_str(
        [
            (payload or {}).get("ItemId") if isinstance(payload, dict) else "",
            now.get("jellyfin_item_id"),
        ]
    )
    if not item_id:
        return None
    play_session_id = _first_nonempty_str(
        [
            (payload or {}).get("PlaySessionId") if isinstance(payload, dict) else "",
            now.get("jellyfin_play_session_id"),
        ]
    )
    is_paused = bool((payload or {}).get("IsPaused")) if isinstance(payload, dict) else False
    pos_ticks = (payload or {}).get("PositionTicks") if isinstance(payload, dict) else None
    with _USER_WATCH_SYNC_LOCK:
        _STOPPED_USER_WATCH_TARGETS.pop(_user_watch_target_key(uid, item_id, play_session_id), None)
        _USER_WATCH_SYNC_STATE.update(
            {
                "user_id": uid,
                "item_id": item_id,
                "play_session_id": play_session_id,
                "last_progress_mono": time.monotonic(),
                "last_is_paused": is_paused,
                "last_pos_ticks": int(pos_ticks) if pos_ticks is not None else None,
                "wrote_nonzero_position": False,
            }
        )
    return {"ok": True, "initialized": True}


def sync_user_watch_progress(
    now: dict | None,
    payload: dict | None,
    *,
    force: bool = False,
    check_current: bool = False,
    captured_stop_seq: int | None = None,
) -> dict[str, object] | None:
    """Sync throttled per-user resume position via ``UserData`` (pause, seek, or >=30s)."""
    uid = _watch_attribution_user_id(now)
    if not uid or not isinstance(now, dict) or not isinstance(payload, dict):
        return None
    if bool(now.get("jellyfin_stopped_emitted")):
        return {"ok": True, "stale": True}
    item_id = _first_nonempty_str([payload.get("ItemId"), now.get("jellyfin_item_id")])
    if not item_id:
        return None
    now_item_id = str(now.get("jellyfin_item_id") or "").strip()
    if now_item_id and canonical_item_id(now_item_id) != canonical_item_id(item_id):
        return {"ok": True, "stale": True}
    play_session_id = _first_nonempty_str(
        [payload.get("PlaySessionId"), now.get("jellyfin_play_session_id")]
    )
    is_paused = bool(payload.get("IsPaused"))
    raw_ticks = payload.get("PositionTicks")
    pos_ticks = max(0, int(raw_ticks)) if raw_ticks is not None else None
    if pos_ticks is None or pos_ticks <= 0:
        return {"ok": True, "skipped": True}
    now_mono = time.monotonic()

    with _USER_WATCH_SYNC_LOCK:
        if check_current and _is_stale_user_watch_progress_locked(
            uid,
            item_id,
            play_session_id,
            captured_stop_seq=captured_stop_seq,
        ):
            return {"ok": True, "stale": True}
        if not check_current and captured_stop_seq is not None:
            stopped_seq = _STOPPED_USER_WATCH_TARGETS.get(
                _user_watch_target_key(uid, item_id, play_session_id)
            )
            if stopped_seq is not None and stopped_seq > captured_stop_seq:
                return {"ok": True, "stale": True}
        same_target = (
            _USER_WATCH_SYNC_STATE.get("user_id") == uid
            and _USER_WATCH_SYNC_STATE.get("item_id") == item_id
            and _USER_WATCH_SYNC_STATE.get("play_session_id") == play_session_id
        )
        last_mono = float(_USER_WATCH_SYNC_STATE.get("last_progress_mono") or 0.0)
        elapsed = now_mono - last_mono if last_mono > 0.0 else USER_WATCH_PROGRESS_MIN_INTERVAL_SEC
        last_paused = _USER_WATCH_SYNC_STATE.get("last_is_paused")
        last_ticks = _USER_WATCH_SYNC_STATE.get("last_pos_ticks")
        seek_jumped = False
        if same_target and last_ticks is not None:
            expected_delta_sec = 0.0 if is_paused else max(0.0, elapsed)
            actual_delta_sec = (pos_ticks - int(last_ticks)) / 10_000_000.0
            if abs(actual_delta_sec - expected_delta_sec) >= 15.0:
                seek_jumped = True
        due = (
            force
            or not same_target
            or last_paused != is_paused
            or seek_jumped
            or elapsed >= USER_WATCH_PROGRESS_MIN_INTERVAL_SEC
        )
        if not due:
            return {"ok": True, "throttled": True}
        _USER_WATCH_SYNC_STATE.update(
            {
                "user_id": uid,
                "item_id": item_id,
                "play_session_id": play_session_id,
                "last_progress_mono": now_mono,
                "last_is_paused": is_paused,
                "last_pos_ticks": pos_ticks,
                "wrote_nonzero_position": True,
            }
        )

    return jellyfin_receiver.send_user_item_userdata_once(
        uid,
        item_id,
        position_ticks=pos_ticks,
    )


def sync_user_watch_stopped(
    now: dict | None, payload: dict | None
) -> dict[str, object] | None:
    """Sync per-user watch state on stop via ``UserData`` (resume) or ``PlayedItems`` (completion)."""
    global _USER_WATCH_STOP_SEQ
    uid = _watch_attribution_user_id(now)
    if not uid or not isinstance(now, dict) or not isinstance(payload, dict):
        return None
    item_id = _first_nonempty_str([payload.get("ItemId"), now.get("jellyfin_item_id")])
    if not item_id:
        return None
    play_session_id = _first_nonempty_str(
        [payload.get("PlaySessionId"), now.get("jellyfin_play_session_id")]
    )
    raw_ticks = payload.get("PositionTicks")
    pos_ticks = max(0, int(raw_ticks)) if raw_ticks is not None else None
    raw_run = payload.get("RunTimeTicks")
    run_ticks = int(raw_run) if raw_run is not None else None
    mark_played = False
    if pos_ticks is not None and run_ticks is not None and run_ticks > 0:
        if snap_position_ticks(pos_ticks, run_ticks) >= run_ticks:
            mark_played = True
    if not mark_played and payload.get("PlayedPercentage") is not None:
        try:
            if float(payload.get("PlayedPercentage")) >= (complete_ratio() * 100.0):
                mark_played = True
        except (TypeError, ValueError):
            pass

    target_key = _user_watch_target_key(uid, item_id, play_session_id)
    with _USER_WATCH_SYNC_LOCK:
        _USER_WATCH_STOP_SEQ += 1
        _STOPPED_USER_WATCH_TARGETS[target_key] = _USER_WATCH_STOP_SEQ
        if len(_STOPPED_USER_WATCH_TARGETS) > _STOPPED_USER_WATCH_MAX_ENTRIES:
            oldest_key = min(_STOPPED_USER_WATCH_TARGETS, key=_STOPPED_USER_WATCH_TARGETS.get)
            _STOPPED_USER_WATCH_TARGETS.pop(oldest_key, None)
        state_matches = (
            _USER_WATCH_SYNC_STATE.get("user_id") == uid
            and canonical_item_id(str(_USER_WATCH_SYNC_STATE.get("item_id") or ""))
            == canonical_item_id(item_id)
            and (
                not play_session_id
                or not _USER_WATCH_SYNC_STATE.get("play_session_id")
                or _USER_WATCH_SYNC_STATE.get("play_session_id") == play_session_id
            )
        )
        had_nonzero_progress = bool(
            state_matches and _USER_WATCH_SYNC_STATE.get("wrote_nonzero_position")
        )
        if state_matches:
            _USER_WATCH_SYNC_STATE.update(
                {
                    "user_id": "",
                    "item_id": "",
                    "play_session_id": "",
                    "last_progress_mono": 0.0,
                    "last_is_paused": None,
                    "last_pos_ticks": None,
                    "wrote_nonzero_position": False,
                }
            )

    if mark_played:
        played_res = jellyfin_receiver.send_user_played_item_once(uid, item_id)
        if played_res.get("ok") and (
            had_nonzero_progress or (pos_ticks is not None and pos_ticks > 0)
        ):
            jellyfin_receiver.send_user_item_userdata_once(
                uid,
                item_id,
                position_ticks=0,
                played=True,
            )
        return played_res

    if pos_ticks is not None and pos_ticks > 0:
        res = jellyfin_receiver.send_user_item_userdata_once(
            uid,
            item_id,
            position_ticks=pos_ticks,
        )
        return {**res, "marked_played": False}
    return {"ok": True, "marked_played": False, "skipped": True}


def _on_receiver_progress_payload(
    payload: dict, progress_context: dict | None = None
) -> None:
    if isinstance(progress_context, dict) and "now" in progress_context:
        captured_now = progress_context.get("now")
        raw_seq = progress_context.get("stop_seq")
        captured_stop_seq = int(raw_seq) if isinstance(raw_seq, int) else None
    else:
        captured_now = dict(state.NOW_PLAYING) if isinstance(state.NOW_PLAYING, dict) else None
        captured_stop_seq = None
    sync_user_watch_progress(
        captured_now if isinstance(captured_now, dict) else None,
        payload,
        check_current=True,
        captured_stop_seq=captured_stop_seq,
    )


class CommandReqLike(Protocol):
    """Duck-typed view of the routes JellyfinCommandReq model."""

    action: str | None
    url: str | None
    start_pos: float | None
    payload: dict | None


def _first_nonempty_str(values: list[object]) -> str:
    for v in values:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def catalog_token() -> str:
    """Credential selected for catalog, metadata, and media requests."""
    return jellyfin_receiver.catalog_token()


def extract_play_url(payload: dict | None) -> str:
    if not isinstance(payload, dict):
        return ""
    # Common direct fields.
    url = _first_nonempty_str(
        [
            payload.get("url"),
            payload.get("stream_url"),
            payload.get("playback_url"),
            payload.get("direct_stream_url"),
            payload.get("transcoding_url"),
        ]
    )
    if url:
        return url

    # Common nested item/media-source fields.
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    media_sources = payload.get("MediaSources")
    if not isinstance(media_sources, list):
        media_sources = item.get("MediaSources") if isinstance(item, dict) else None
    first_media = (
        media_sources[0]
        if isinstance(media_sources, list) and media_sources and isinstance(media_sources[0], dict)
        else {}
    )
    url = _first_nonempty_str(
        [
            first_media.get("DirectStreamUrl"),
            first_media.get("TranscodingUrl"),
        ]
    )
    if url:
        return url

    # Fallback for command payload wrappers.
    play_cmd = payload.get("playCommand") if isinstance(payload.get("playCommand"), dict) else {}
    return _first_nonempty_str(
        [play_cmd.get("url"), play_cmd.get("stream_url"), play_cmd.get("playback_url")]
    )


def extract_item_id(payload: dict | None) -> str:
    if not isinstance(payload, dict):
        return ""
    direct = _first_nonempty_str(
        [
            payload.get("item_id"),
            payload.get("itemId"),
            payload.get("ItemId"),
            payload.get("id"),
            payload.get("Id"),
        ]
    )
    if direct:
        return direct
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    return _first_nonempty_str(
        [item.get("id"), item.get("Id"), item.get("item_id"), item.get("itemId")]
    )


def canonical_item_id(raw: str | None) -> str:
    """Normalize Jellyfin ids for dedupe across hyphenated/non-hyphenated forms."""
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    return s.replace("-", "")


def canonical_media_source_id(raw: str | None) -> str:
    return str(raw or "").strip().lower()


def _is_non_http_scheme_url(raw: str) -> bool:
    parts = urlsplit(raw)
    scheme = (parts.scheme or "").strip().lower()
    if scheme and scheme not in ("http", "https"):
        return True
    if not scheme:
        m = re.search(r"\b([a-z][a-z0-9+.-]*)://", raw, re.IGNORECASE)
        if m and m.group(1).lower() not in ("http", "https"):
            return True
    return False


def extract_item_id_from_url(raw_url: str | None) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(u)
    if parsed_sentinel is not None and parsed_sentinel.get("item_id"):
        return canonical_item_id(parsed_sentinel["item_id"])
    try:
        if _is_non_http_scheme_url(u):
            return ""
        parts = urlsplit(u)
        segs = [seg for seg in (parts.path or "").split("/") if seg]
        for idx, seg in enumerate(segs):
            low = seg.lower()
            if low in ("videos", "items") and idx + 1 < len(segs):
                return canonical_item_id(segs[idx + 1])
    except Exception:
        return ""
    return ""


def canonical_url_key(raw_url: str | None) -> str:
    """
    Build a stable Jellyfin media key from url for dedupe.
    Prefer canonical item id from /Videos/<id>/ or /Items/<id>/ path and
    include mediaSourceId when present so multi-version items do not collapse.
    """
    u = str(raw_url or "").strip()
    if not u:
        return ""
    try:
        parts = urlsplit(u)
        iid = extract_item_id_from_url(u)
        if iid:
            q = dict(parse_qsl(parts.query, keep_blank_values=True))
            mid = canonical_media_source_id(
                _first_nonempty_str(
                    [q.get("mediaSourceId"), q.get("MediaSourceId"), q.get("mediasourceid")]
                )
            )
            if mid:
                return f"{iid}::{mid}"
            return iid
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, "", ""))
    except Exception:
        return u


def extract_media_source_id(payload: dict | None) -> str:
    if not isinstance(payload, dict):
        return ""
    direct = _first_nonempty_str(
        [
            payload.get("media_source_id"),
            payload.get("mediaSourceId"),
            payload.get("MediaSourceId"),
        ]
    )
    if direct:
        return direct
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    media_sources = payload.get("MediaSources")
    if not isinstance(media_sources, list):
        media_sources = item.get("MediaSources") if isinstance(item, dict) else None
    first_media = (
        media_sources[0]
        if isinstance(media_sources, list) and media_sources and isinstance(media_sources[0], dict)
        else {}
    )
    return _first_nonempty_str(
        [
            first_media.get("Id"),
            first_media.get("id"),
            first_media.get("MediaSourceId"),
            first_media.get("mediaSourceId"),
        ]
    )


def extract_item_ids(payload: dict | None) -> list[str]:
    if not isinstance(payload, dict):
        return []
    raw = payload.get("ItemIds")
    if not isinstance(raw, list):
        raw = payload.get("item_ids")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for it in raw:
        s = str(it or "").strip()
        if s:
            out.append(s)
    return out


def extract_playlist_items(payload: dict | None) -> list[dict[str, str]]:
    """
    Return playlist entries from common Jellyfin payload shapes.
    Output entries use keys: id, title, media_source_id.
    """
    if not isinstance(payload, dict):
        return []
    out: list[dict[str, str]] = []

    def _append_entry(item_id: str, title: str = "", media_source_id: str = "") -> None:
        iid = str(item_id or "").strip()
        if not iid:
            return
        out.append(
            {
                "id": iid,
                "title": str(title or "").strip(),
                "media_source_id": str(media_source_id or "").strip(),
            }
        )

    # Rich Items list (e.g., [{"Id":"...","Name":"...","MediaSourceId":"..."}]).
    for key in ("Items", "items", "PlaylistItems", "playlist_items"):
        raw_items = payload.get(key)
        if isinstance(raw_items, list):
            for it in raw_items:
                if not isinstance(it, dict):
                    continue
                item_id = _first_nonempty_str(
                    [it.get("Id"), it.get("id"), it.get("ItemId"), it.get("itemId")]
                )
                title = _first_nonempty_str(
                    [it.get("Name"), it.get("name"), it.get("Title"), it.get("title")]
                )
                media_source_id = _first_nonempty_str(
                    [
                        it.get("MediaSourceId"),
                        it.get("mediaSourceId"),
                        it.get("MediaSourceID"),
                        it.get("media_source_id"),
                    ]
                )
                _append_entry(item_id, title, media_source_id)
            if out:
                return out

    # Fallback to ItemIds list.
    for iid in extract_item_ids(payload):
        _append_entry(iid)
    return out


def extract_play_mode(payload: dict | None) -> str:
    if not isinstance(payload, dict):
        return ""
    mode = _first_nonempty_str(
        [
            payload.get("PlayCommand"),
            payload.get("play_command"),
            payload.get("PlayMode"),
            payload.get("play_mode"),
            payload.get("commandMode"),
            payload.get("mode"),
        ]
    ).lower()
    aliases = {
        "playnext": "playnext",
        "next": "playnext",
        "playlast": "playlast",
        "enqueue": "playlast",
        "playnow": "playnow",
        "replaceall": "playnow",
    }
    return aliases.get(mode, mode)


def normalize_action(action: str | None, payload: dict | None) -> str:
    raw = (action or "").strip().lower()
    if not raw and isinstance(payload, dict):
        raw = _first_nonempty_str(
            [
                payload.get("action"),
                payload.get("Action"),
                payload.get("command"),
                payload.get("Command"),
                payload.get("name"),
                payload.get("Name"),
            ]
        ).lower()
    aliases = {
        "playnow": "play",
        "playnext": "next",
        "nexttrack": "next",
        "previoustrack": "previous",
        "setvolume": "set_volume",
        "muteaudio": "mute",
        "unmuteaudio": "unmute",
        "pauseplayback": "pause",
        "resumeback": "resume",
        "unpause": "resume",
        "unpauseplayback": "resume",
        "resumeplayback": "resume",
        # Single buttons on the Jellyfin remote: the client sends one command
        # for both directions and expects the device to decide which way.
        "playpause": "play_pause",
        "togglepause": "play_pause",
        "togglemute": "toggle_mute",
        "fastforward": "fast_forward",
    }
    return aliases.get(raw, raw)


# Advertising PlayState authorizes the server to send any PlaystateCommand,
# including the skip pair. These match Jellyfin's own client defaults.
SKIP_BACK_SEC = 10.0
SKIP_FORWARD_SEC = 30.0


def playback_is_paused() -> bool:
    """Current pause state, for resolving a PlayPause toggle."""
    try:
        if not bool(player.is_playing()):
            return True
        props = player.mpv_get_many(["pause"])
    except Exception:
        return False
    if isinstance(props, dict) and props.get("pause") is not None:
        return bool(props.get("pause"))
    return str(getattr(state, "SESSION_STATE", "") or "").strip().lower() == "paused"


def playback_is_muted() -> bool:
    """Current mute state, for resolving a ToggleMute command."""
    try:
        props = player.mpv_get_many(["mute"])
    except Exception:
        return False
    return bool(props.get("mute")) if isinstance(props, dict) else False


def ticks_to_seconds(value: object) -> float | None:
    try:
        v = float(value)
    except Exception:
        return None
    # Jellyfin ticks are 10,000,000 per second.
    if abs(v) > 1_000_000:
        return v / 10_000_000.0
    return v


def extract_seek_seconds(req: CommandReqLike) -> float | None:
    if req.start_pos is not None:
        return float(req.start_pos)
    payload = req.payload if isinstance(req.payload, dict) else {}
    for key in ("position", "seek", "PositionMs", "position_ms"):
        if key in payload:
            sec = ticks_to_seconds(payload.get(key))
            if sec is not None:
                # PositionMs style values should be converted from ms when small.
                if key.lower().endswith("ms"):
                    return sec / 1000.0
                return sec
    for key in ("PositionTicks", "position_ticks", "SeekPositionTicks", "seek_position_ticks"):
        if key in payload:
            sec = ticks_to_seconds(payload.get(key))
            if sec is not None:
                return sec
    return None


def extract_start_seconds(req: CommandReqLike) -> float | None:
    if req.start_pos is not None:
        return float(req.start_pos)
    payload = req.payload if isinstance(req.payload, dict) else {}
    for key in ("StartPositionTicks", "start_position_ticks", "position", "PositionTicks"):
        if key in payload:
            sec = ticks_to_seconds(payload.get(key))
            if sec is not None:
                return sec
    return None


def extract_command_id(req: CommandReqLike) -> str:
    payload = req.payload if isinstance(req.payload, dict) else {}
    return _first_nonempty_str(
        [
            payload.get("CommandId"),
            payload.get("commandId"),
            payload.get("MessageId"),
            payload.get("messageId"),
            payload.get("EventId"),
            payload.get("eventId"),
        ]
    )


def extract_volume(req: CommandReqLike) -> float | None:
    payload = req.payload if isinstance(req.payload, dict) else {}
    for key in ("volume", "Volume", "volume_level", "VolumeLevel"):
        if key in payload:
            try:
                v = float(payload.get(key))
                return max(0.0, min(200.0, v))
            except Exception:
                continue
    return None


def normalize_source_url(raw_url: str, *, server_url: str, api_key: str) -> str:
    u = (raw_url or "").strip()
    if not u:
        return ""
    if u.startswith("http://") or u.startswith("https://"):
        if server_url and _same_origin(u, server_url):
            try:
                parts = urlsplit(u)
                if parts.path.lower().endswith(".m3u8"):
                    pairs = parse_qsl(parts.query, keep_blank_values=True)
                    keys = {k for k, _ in pairs}
                    if "ApiKey" not in keys and "api_key" in keys:
                        promoted = [
                            ("ApiKey" if k == "api_key" else k, v) for k, v in pairs
                        ]
                        return urlunsplit(
                            (
                                parts.scheme,
                                parts.netloc,
                                parts.path,
                                urlencode(promoted),
                                parts.fragment,
                            )
                        )
            except Exception as exc:
                logger.debug("jellyfin_apikey_promotion_skipped error=%s", type(exc).__name__)
        return u
    base = (server_url or "").strip().rstrip("/")
    if not base:
        return u
    path = u if u.startswith("/") else f"/{u}"
    abs_url = f"{base}{path}"
    token = (api_key or "").strip()
    if not token:
        return abs_url
    try:
        parts = urlsplit(abs_url)
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        if "api_key" not in q and "ApiKey" not in q:
            key_name = "ApiKey" if parts.path.lower().endswith(".m3u8") else "api_key"
            q[key_name] = token
            return urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment)
            )
        return abs_url
    except Exception:
        return abs_url


def build_item_stream_url(
    item_id: str,
    *,
    server_url: str,
    api_key: str,
    media_source_id: str = "",
    audio_stream_index: str = "",
    subtitle_stream_index: str = "",
) -> str:
    iid = (item_id or "").strip()
    base = (server_url or "").strip().rstrip("/")
    if not iid or not base:
        return ""
    params = {"static": "true"}
    if media_source_id:
        params["mediaSourceId"] = media_source_id
    if audio_stream_index != "":
        params["audioStreamIndex"] = str(audio_stream_index)
    if subtitle_stream_index != "":
        params["subtitleStreamIndex"] = str(subtitle_stream_index)
    if api_key:
        params["api_key"] = api_key
    return f"{base}/Videos/{iid}/stream?{urlencode(params)}"


def build_item_transcode_url(
    item_id: str,
    *,
    server_url: str,
    api_key: str,
    media_source_id: str = "",
    audio_stream_index: str = "",
    subtitle_stream_index: str = "",
    max_height: int | None = None,
    max_streaming_bitrate: int | None = None,
    device_id: str = "",
) -> str:
    iid = (item_id or "").strip()
    base = (server_url or "").strip().rstrip("/")
    if not iid or not base:
        return ""
    params: dict[str, str] = {
        "VideoCodec": "h264",
        "AudioCodec": "aac,mp3,ac3,eac3,opus",
        "SegmentContainer": "ts",
        "BreakOnNonKeyFrames": "True",
    }
    clean_device_id = str(device_id or "").strip()
    if clean_device_id:
        params["DeviceId"] = clean_device_id
    # Jellyfin 10.9+ DynamicHlsController authenticates query-string credentials
    # via PascalCase ``ApiKey`` and rejects lowercase ``api_key`` with HTTP 401.
    if api_key:
        params["ApiKey"] = api_key
    if media_source_id:
        params["MediaSourceId"] = media_source_id
    if audio_stream_index != "":
        params["AudioStreamIndex"] = str(audio_stream_index)
    if subtitle_stream_index != "":
        params["SubtitleStreamIndex"] = str(subtitle_stream_index)
    if max_height is not None:
        try:
            h = int(max_height)
            if h > 0:
                params["MaxHeight"] = str(h)
        except Exception:
            pass
    if max_streaming_bitrate is not None:
        try:
            bps = int(max_streaming_bitrate)
            if bps > 0:
                params["MaxStreamingBitrate"] = str(bps)
                params["VideoBitrate"] = str(bps)
        except Exception:
            pass
    return f"{base}/Videos/{iid}/master.m3u8?{urlencode(params)}"


def normalize_playback_mode(raw: object) -> str:
    s = str(raw or "").strip().lower()
    if s in ("direct", "transcode", "auto"):
        return s
    return "auto"


def extract_audio_stream_index(payload: dict | None) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("AudioStreamIndex", "audioStreamIndex", "audio_stream_index"):
        if key in payload:
            try:
                return str(int(payload.get(key)))
            except Exception:
                continue
    return ""


def extract_subtitle_stream_index(payload: dict | None) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("SubtitleStreamIndex", "subtitleStreamIndex", "subtitle_stream_index"):
        if key in payload:
            try:
                return str(int(payload.get(key)))
            except Exception:
                continue
    return ""


def apply_stream_params(
    url: str, *, audio_stream_index: str = "", subtitle_stream_index: str = ""
) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    if audio_stream_index == "" and subtitle_stream_index == "":
        return u
    try:
        p = urlsplit(u)
        q = dict(parse_qsl(p.query, keep_blank_values=True))
        # Normalize key case by endpoint type:
        #  - direct stream endpoints use lower camel-case keys
        #  - master transcode endpoints commonly use PascalCase keys
        path = str(p.path or "").strip().lower()
        is_master = path.endswith("/master.m3u8")
        audio_key = "AudioStreamIndex" if is_master else "audioStreamIndex"
        sub_key = "SubtitleStreamIndex" if is_master else "subtitleStreamIndex"
        for k in ("audioStreamIndex", "AudioStreamIndex", "audiostreamindex"):
            q.pop(k, None)
        for k in ("subtitleStreamIndex", "SubtitleStreamIndex", "subtitlestreamindex"):
            q.pop(k, None)
        if audio_stream_index != "":
            q[audio_key] = str(audio_stream_index)
        if subtitle_stream_index != "":
            q[sub_key] = str(subtitle_stream_index)
        return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), p.fragment))
    except Exception:
        return u


def apply_media_source_param(url: str, *, media_source_id: str = "") -> str:
    u = str(url or "").strip()
    mid = str(media_source_id or "").strip()
    if not u or not mid:
        return u
    try:
        p = urlsplit(u)
        q = dict(parse_qsl(p.query, keep_blank_values=True))
        if "mediaSourceId" not in q and "MediaSourceId" not in q:
            q["mediaSourceId"] = mid
        return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), p.fragment))
    except Exception:
        return u


def extract_media_source_id_from_url(url: str) -> str:
    parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(url)
    if parsed_sentinel is not None and parsed_sentinel.get("media_source_id"):
        return str(parsed_sentinel["media_source_id"] or "").strip()
    try:
        q = dict(parse_qsl(urlsplit(str(url or "").strip()).query, keep_blank_values=True))
        return _first_nonempty_str(
            [
                q.get("mediaSourceId"),
                q.get("MediaSourceId"),
                q.get("mediasourceid"),
            ]
        )
    except Exception:
        return ""


def extract_audio_stream_index_from_url(url: str) -> str:
    try:
        q = dict(parse_qsl(urlsplit(str(url or "").strip()).query, keep_blank_values=True))
        for key in ("audioStreamIndex", "AudioStreamIndex", "audiostreamindex"):
            if key in q:
                return str(int(str(q.get(key) or "").strip()))
    except Exception:
        return ""
    return ""


def extract_subtitle_stream_index_from_url(url: str) -> str:
    try:
        q = dict(parse_qsl(urlsplit(str(url or "").strip()).query, keep_blank_values=True))
        for key in ("subtitleStreamIndex", "SubtitleStreamIndex", "subtitlestreamindex"):
            if key in q:
                return str(int(str(q.get(key) or "").strip()))
    except Exception:
        return ""
    return ""


def extract_item_id_from_url_raw(raw_url: str | None) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(u)
    if parsed_sentinel is not None and parsed_sentinel.get("item_id"):
        return str(parsed_sentinel["item_id"]).strip()
    try:
        if _is_non_http_scheme_url(u):
            return ""
        parts = urlsplit(u)
        segs = [seg for seg in (parts.path or "").split("/") if seg]
        for idx, seg in enumerate(segs):
            low = seg.lower()
            if low in ("videos", "items") and idx + 1 < len(segs):
                return str(segs[idx + 1] or "").strip()
    except Exception:
        return ""
    return ""


def url_origin(url: str) -> str:
    try:
        p = urlsplit(str(url or "").strip())
        scheme = (p.scheme or "").strip().lower()
        if scheme in ("http", "https") and p.netloc:
            return f"{scheme}://{p.netloc}"
    except Exception:
        return ""
    return ""


def _origin_tuple(value: object) -> tuple[str, str, int] | None:
    parsed = url_boundary.parse_url(value)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    return (parsed.scheme, parsed.hostname, int(parsed.port or default_port))


def _same_origin(left: object, right: object) -> bool:
    lo = _origin_tuple(left)
    ro = _origin_tuple(right)
    return bool(lo and ro and lo == ro)


def validate_server_url(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="server_url is required")
    parsed = url_boundary.parse_url(raw)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(
            status_code=400, detail="server_url must be a valid http or https URL"
        )
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="server_url must not contain credentials")
    if parsed.query or parsed.fragment:
        raise HTTPException(
            status_code=400, detail="server_url must not contain a query or fragment"
        )
    if url_boundary.is_forbidden_ip_literal(
        parsed.hostname
    ) or url_boundary.has_forbidden_resolved_address(parsed.hostname):
        raise HTTPException(status_code=400, detail="server_url targets a forbidden address")
    return raw


def _extract_play_session_id_from_url(url: str) -> str:
    try:
        q = dict(parse_qsl(urlsplit(str(url or "").strip()).query, keep_blank_values=True))
        return _first_nonempty_str(
            [
                q.get("PlaySessionId"),
                q.get("playSessionId"),
                q.get("play_session_id"),
            ]
        )
    except Exception:
        return ""


def _extract_device_id_from_url(url: str) -> str:
    try:
        q = dict(parse_qsl(urlsplit(str(url or "").strip()).query, keep_blank_values=True))
        return _first_nonempty_str(
            [
                q.get("DeviceId"),
                q.get("deviceId"),
                q.get("device_id"),
            ]
        )
    except Exception:
        return ""


def _active_configured_server_url(st: object = None) -> str:
    if isinstance(st, dict):
        if "enabled" in st and not bool(st.get("enabled")):
            return ""
        return str(st.get("server_url") or "").strip()
    try:
        return str(jellyfin_receiver.configured_server_url() or "").strip()
    except Exception:
        return ""


def _belongs_to_primary_jellyfin(
    entry: dict | None,
    *,
    configured_server_url: str | None = None,
    require_configured_origin: bool = False,
) -> bool:
    if not isinstance(entry, dict):
        return False
    browse_sid = str(entry.get("browse_server_id") or "").strip()
    if browse_sid and browse_sid != "jf_primary":
        return False
    raw_url = str(entry.get("url") or "").strip()
    classified_provider = media_identity.classify_provider(raw_url, item=entry)
    if classified_provider not in ("jellyfin", "emby", "other"):
        return False
    sentinel_provider = media_identity.is_sentinel_media_url(raw_url)
    if sentinel_provider is not None and sentinel_provider != "jellyfin":
        return False
    parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(raw_url)
    if parsed_sentinel is not None:
        sentinel_sid = str(parsed_sentinel.get("server_id") or "").strip()
        return sentinel_sid in ("", "jf_primary")
    parsed = url_boundary.parse_url(raw_url)
    if raw_url and (parsed is None or parsed.scheme not in ("", "http", "https")):
        return False
    item_origin = url_origin(raw_url)
    if not item_origin:
        # Legacy snapshots can omit a URL. Per-user writes need a verified
        # primary origin or the explicit Jellyfin placeholder handled above.
        return not require_configured_origin
    if configured_server_url is None:
        configured_server_url = _active_configured_server_url()
    cfg_origin = url_origin(configured_server_url)
    if not cfg_origin:
        return not require_configured_origin
    return _same_origin(item_origin, cfg_origin)


def _is_custom_jellyfin_item(entry: dict | None) -> bool:
    if not isinstance(entry, dict):
        return False
    provider = str(entry.get("provider") or "").strip().lower()
    if provider not in ("jellyfin", "emby"):
        return False
    browse_sid = str(entry.get("browse_server_id") or "").strip()
    if not browse_sid:
        parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(entry.get("url"))
        browse_sid = str((parsed_sentinel or {}).get("server_id") or "").strip()
    return bool(browse_sid and browse_sid not in ("jf_primary", "external"))


def looks_like_media_url(url: str) -> bool:
    try:
        raw = str(url or "").strip()
        if _is_non_http_scheme_url(raw):
            return False
        p = urlsplit(raw)
        path = (p.path or "").lower()
        if "/items/" in path or "/videos/" in path:
            return True
        host = (p.netloc or "").lower()
        return "jellyfin" in host or "emby" in host
    except Exception:
        return False


def track_type_is_subtitle(raw_type: object) -> bool:
    return str(raw_type or "").strip().lower() in {"sub", "subtitle", "subtitles"}


def effective_playback_mode(settings: dict | None = None) -> str:
    src = (
        settings
        if isinstance(settings, dict)
        else (state.get_settings() if hasattr(state, "get_settings") else {})
    )
    val = src.get("jellyfin_playback_mode") if isinstance(src, dict) else None
    if val is None or str(val).strip() == "":
        val = runtime_config.snapshot().raw("RELAYTV_JELLYFIN_PLAYBACK_MODE", "auto")
    return normalize_playback_mode(val)


def native_auto_transcode_guard_active(*, profile: dict | None = None) -> bool:
    # Native composed playback used to blanket-force transcode in auto mode.
    # That was safe but too conservative, especially on healthy Intel/QSV and
    # Intel/VAAPI hosts. Keep an override env, otherwise only force transcode
    # for native runtimes with riskier decode profiles.
    try:
        native_active = bool(player.native_qt_runtime_active())
    except Exception:
        native_active = False
    if not native_active:
        return False

    raw = str(os.getenv("RELAYTV_JELLYFIN_NATIVE_AUTO_TRANSCODE") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False

    vp = profile if isinstance(profile, dict) else {}
    decode_profile = str(vp.get("decode_profile") or "").strip().lower()
    # ``arm_safe`` (Pi 4 / Pi 5 / ARM64) delegates per-item direct vs transcode
    # decisions to ``auto_prefers_transcode`` -> ``video_profile.codec_requires_transcode``
    # so 8-bit SDR H.264 <= 1080p direct-streams cleanly without needless HLS re-encoding.
    if decode_profile in ("intel_amd64_qsv", "intel_amd64_vaapi", "nvidia_cuda", "arm_safe"):
        return False
    if decode_profile == "vaapi_generic" and (
        bool(vp.get("vaapi_hevc_10bit"))
        or str(vp.get("gpu_vendor") or "").strip().lower() == "amd"
    ):
        return False
    if decode_profile in ("software", "vaapi_generic", "vulkan_generic"):
        return True
    # Unknown native profile stays conservative.
    return True


def _manual_quality_height(settings: dict | None) -> int:
    if isinstance(settings, dict) and str(settings.get("quality_mode")).strip().lower() == "manual":
        cap = str(settings.get("quality_cap") or "").strip()
        try:
            return int(cap) if cap.isdigit() else 0
        except ValueError:
            pass
    return 0


def target_max_streaming_bitrate(
    *,
    profile: dict | None = None,
    settings: dict | None = None,
) -> int:
    # Allow an explicit override for deployments that need tighter control.
    try:
        raw = int(float(os.getenv("RELAYTV_JELLYFIN_MAX_STREAMING_BITRATE", "0") or "0"))
        if raw > 0:
            return raw
    except Exception:
        pass

    cap = _manual_quality_height(settings)
    vp = profile if isinstance(profile, dict) else {}
    if cap <= 0:
        try:
            cap = int(vp.get("display_cap_height") or 0)
        except Exception:
            cap = 0

    if cap <= 0:
        return 18_000_000
    if cap <= 360:
        return 2_500_000
    if cap <= 480:
        return 4_000_000
    if cap <= 720:
        return 8_000_000
    if cap <= 1080:
        return 18_000_000
    if cap <= 1440:
        return 28_000_000
    return 35_000_000


def _playback_height(profile: dict, settings: dict | None) -> int:
    try:
        height = max(0, int(profile.get("display_cap_height") or 0))
    except (ValueError, TypeError, OverflowError):
        height = 0
    if video_profile.is_pi4(profile):
        limit = video_profile.PI4_MAX_HEIGHT
        return min(height or limit, _manual_quality_height(settings) or limit, limit)
    return height


def transcode_target_limits(
    *,
    profile: dict | None = None,
    settings: dict | None = None,
) -> tuple[int, int]:
    """Return ``(max_height, max_streaming_bitrate)`` for an H.264 transcode target.

    ``max_height`` is 0 when uncapped. Pi 4 and desktop GPUs with software
    H.264 decoding get at most 1080p. Lower caps and bitrate overrides still win.
    """
    vp = profile if isinstance(profile, dict) else {}
    cap_height = _playback_height(vp, settings)
    if video_profile.is_pi4(vp):
        return cap_height, target_max_streaming_bitrate(profile={"display_cap_height": cap_height})
    bitrate = target_max_streaming_bitrate(profile=vp, settings=settings)
    if video_profile.verified_hwdec_support(vp, "h264") is False:
        cap_height = min(cap_height, 1080) if cap_height > 0 else 1080
        bitrate = min(bitrate, target_max_streaming_bitrate(profile={"display_cap_height": 1080}))
    return cap_height, bitrate


def apply_transcode_url_limits(url: str, *, max_height: int, pi4: bool = False) -> str:
    """Constrain the actual HLS request, even when PlaybackInfo ignores the limits."""
    if max_height <= 0:
        return url
    parts = urlsplit(url)
    max_width = (
        video_profile.PI4_MAX_WIDTH
        if pi4
        else max(2, int(round(max_height * 16 / 9 / 2) * 2))
    )
    limits: dict[str, int | float] = {
        "MaxWidth": max_width,
        "MaxHeight": max_height,
    }
    if pi4:
        limits["MaxFramerate"] = video_profile.PI4_MAX_FPS
    names = {key.lower(): key for key in limits}
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        name = names.get(key.lower())
        if name:
            try:
                cap = float(value) if name == "MaxFramerate" else int(value)
                if 0 < cap < limits[name]:
                    limits[name] = cap
            except (ValueError, OverflowError):
                pass
        elif key.lower() != "allowvideostreamcopy":
            query.append((key, value))
    query.extend(limits.items())
    query.append(("AllowVideoStreamCopy", "false"))
    return urlunsplit(parts._replace(query=urlencode(query)))


def apply_pi4_transcode_limits(url: str, *, max_height: int) -> str:
    """Constrain the actual HLS request for Pi 4, even when PlaybackInfo ignores the limits."""
    return apply_transcode_url_limits(url, max_height=max_height, pi4=True)


def auto_prefers_transcode(
    *,
    item_detail: dict | None,
    profile: dict | None,
    settings: dict | None = None,
) -> tuple[bool, str]:
    detail = item_detail if isinstance(item_detail, dict) else {}
    vp = profile if isinstance(profile, dict) else {}
    if video_profile.is_pi4(vp):
        vp = dict(vp, display_cap_height=_playback_height(vp, settings))
    return video_profile.codec_requires_transcode(
        video_codec=detail.get("video_codec"),
        video_height=detail.get("video_height"),
        video_width=detail.get("video_width"),
        video_fps=detail.get("video_fps"),
        video_bit_depth=detail.get("video_bit_depth"),
        bitrate_bps=detail.get("video_bitrate"),
        video_profile_name=detail.get("video_profile") or detail.get("profile") or "",
        video_range=detail.get("video_range") or detail.get("videoRange") or "",
        video_range_type=detail.get("video_range_type") or detail.get("videoRangeType") or "",
        dv_profile=detail.get("dv_profile") if detail.get("dv_profile") is not None else detail.get("DvProfile"),
        profile=vp,
    )


_IMAGE_SUBTITLE_CODECS = frozenset(
    {
        "pgssub",
        "hdmv_pgs_subtitle",
        "dvdsub",
        "dvd_subtitle",
        "vobsub",
        "dvbsub",
        "dvb_subtitle",
        "xsub",
    }
)


def _project_detail_media_source(detail: object, media_source_id: str = "") -> dict[str, object]:
    if not isinstance(detail, dict):
        return {}
    wanted = str(media_source_id or "").strip()
    if not wanted:
        return detail
    media_sources = detail.get("media_sources")
    if not isinstance(media_sources, list):
        return detail
    for ms in media_sources:
        if not isinstance(ms, dict):
            continue
        ms_id = str(ms.get("media_source_id") or ms.get("id") or "").strip()
        if ms_id == wanted:
            projected = dict(detail)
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
    return detail


def _get_item_detail_for_source(
    item_id: str,
    *,
    media_source_id: str = "",
    user_id_override: str = "",
    refresh: bool = False,
) -> dict[str, object]:
    iid = str(item_id or "").strip()
    if not iid:
        return {}
    mid = str(media_source_id or "").strip()
    uid = str(user_id_override or "").strip()
    kwargs: dict[str, object] = {}
    if refresh:
        kwargs["refresh"] = True
    if uid:
        kwargs["user_id_override"] = uid
    if mid:
        try:
            detail = jellyfin_receiver.get_item_detail(iid, media_source_id=mid, **kwargs)
            return _project_detail_media_source(detail, mid)
        except TypeError:
            pass
    try:
        detail = (
            jellyfin_receiver.get_item_detail(iid, **kwargs)
            if kwargs
            else jellyfin_receiver.get_item_detail(iid)
        )
    except TypeError:
        detail = jellyfin_receiver.get_item_detail(iid)
    return _project_detail_media_source(detail, mid)


def _subtitle_requires_transcode(
    detail: dict | None, subtitle_stream_index: str
) -> tuple[bool, str]:
    sidx_raw = str(subtitle_stream_index or "").strip()
    if not sidx_raw or sidx_raw == "-1" or not isinstance(detail, dict):
        return False, ""
    try:
        target_idx = int(sidx_raw)
    except (TypeError, ValueError):
        return False, ""
    if target_idx < 0:
        return False, ""
    subtitle_streams = detail.get("subtitle_streams")
    if not isinstance(subtitle_streams, list):
        return False, ""
    for row in subtitle_streams:
        if not isinstance(row, dict):
            continue
        try:
            if int(row.get("index")) != target_idx:
                continue
        except (TypeError, ValueError):
            continue
        if bool(row.get("is_external")):
            return True, "external_subtitle_requires_transcode"
        codec = str(row.get("codec") or "").strip().lower()
        if codec in _IMAGE_SUBTITLE_CODECS:
            return True, "image_subtitle_burn_in"
        break
    return False, ""


def select_playback_url(
    *,
    item_id: str,
    source_url: str,
    server_url: str,
    api_key: str,
    media_source_id: str = "",
    audio_stream_index: str = "",
    subtitle_stream_index: str = "",
    settings: dict | None = None,
    user_id_override: str = "",
    item_detail: dict[str, object] | None = None,
) -> dict[str, str]:
    iid = str(item_id or "").strip()
    src = str(source_url or "").strip()
    base = str(server_url or "").strip()
    tok = str(api_key or "").strip()
    mid = str(media_source_id or "").strip()
    aidx = str(audio_stream_index or "").strip()
    sidx = str(subtitle_stream_index or "").strip()
    mode = effective_playback_mode(settings)
    if not iid:
        return {"url": src, "mode": "direct", "reason": "no_item_id", "media_source_id": mid}

    if item_detail:
        detail = _project_detail_media_source(item_detail, mid)
    else:
        try:
            detail = _get_item_detail_for_source(
                iid, media_source_id=mid, user_id_override=user_id_override
            )
        except Exception:
            detail = {}
    profile = {}
    try:
        profile = video_profile.get_profile() or {}
    except Exception:
        profile = {}

    prefer_transcode = False
    reason = "direct_mode"
    if mode == "transcode":
        prefer_transcode = True
        reason = "forced_transcode_mode"
    elif mode == "auto":
        if native_auto_transcode_guard_active(profile=profile):
            prefer_transcode = True
            reason = "native_auto_transcode"
        elif not isinstance(detail, dict) or not detail:
            # Compatibility-first fallback: if detail lookup fails, prefer
            # transcode to avoid repeated direct-play failures on unknown codecs.
            prefer_transcode = True
            reason = "auto_no_detail"
        else:
            prefer_transcode, reason = auto_prefers_transcode(
                item_detail=detail, profile=profile, settings=settings
            )
            if not prefer_transcode:
                sub_transcode, sub_reason = _subtitle_requires_transcode(detail, sidx)
                if sub_transcode:
                    prefer_transcode = True
                    reason = sub_reason

    if not src:
        src = build_item_stream_url(
            iid,
            server_url=base,
            api_key=tok,
            media_source_id=mid,
            audio_stream_index=aidx,
            subtitle_stream_index=sidx,
        )

    if not prefer_transcode:
        return {"url": src, "mode": "direct", "reason": reason, "media_source_id": mid}

    cap_height, target_bitrate = transcode_target_limits(
        profile=profile, settings=settings if isinstance(settings, dict) else None
    )
    selected = jellyfin_receiver.resolve_playback_url(
        iid,
        prefer_transcode=True,
        media_source_id=mid,
        audio_stream_index=aidx,
        subtitle_stream_index=sidx,
        max_height=(cap_height if cap_height > 0 else None),
        max_framerate=video_profile.PI4_MAX_FPS if video_profile.is_pi4(profile) else None,
        max_streaming_bitrate=target_bitrate,
        user_id_override=user_id_override,
    )
    t_url = str((selected or {}).get("url") or "").strip()
    t_method = str((selected or {}).get("method") or "").strip()
    t_psid = _first_nonempty_str(
        [
            (selected or {}).get("play_session_id") if isinstance(selected, dict) else "",
            _extract_play_session_id_from_url(t_url),
        ]
    )
    out_mid = _first_nonempty_str([str((selected or {}).get("media_source_id") or "").strip(), mid])
    if not t_url:
        try:
            recv_device_id = str((jellyfin_receiver.status() or {}).get("device_id") or "").strip()
        except Exception:
            recv_device_id = ""
        t_url = build_item_transcode_url(
            iid,
            server_url=base,
            api_key=tok,
            media_source_id=out_mid,
            audio_stream_index=aidx,
            subtitle_stream_index=sidx,
            max_height=(cap_height if cap_height > 0 else None),
            max_streaming_bitrate=target_bitrate,
            device_id=recv_device_id,
        )
        t_method = "fallback_master"
        t_psid = _extract_play_session_id_from_url(t_url)
    if t_url:
        if cap_height > 0:
            t_url = apply_transcode_url_limits(
                t_url,
                max_height=cap_height,
                pi4=video_profile.is_pi4(profile),
            )
        out_selected = {
            "url": t_url,
            "mode": "transcode",
            "reason": reason if reason != "forced_transcode_mode" else "forced_transcode_mode",
            "media_source_id": out_mid,
            "method": t_method,
        }
        if t_psid:
            out_selected["play_session_id"] = t_psid
        t_device_id = _extract_device_id_from_url(t_url)
        if t_device_id:
            out_selected["device_id"] = t_device_id
        return out_selected
    return {"url": src, "mode": "direct", "reason": "transcode_unavailable", "media_source_id": mid}


def first_playable_episode(payload: dict | None) -> dict[str, object]:
    episodes = (
        payload.get("episodes")
        if isinstance(payload, dict) and isinstance(payload.get("episodes"), list)
        else []
    )
    for episode in episodes:
        if not isinstance(episode, dict):
            continue
        episode_id = str(episode.get("item_id") or "").strip()
        if not episode_id:
            continue
        episode_type = str(episode.get("type") or "").strip().lower()
        if episode_type in ("", "episode"):
            return episode
    return {}


def resolve_playable_item(
    item_id: str, *, media_source_id: str = "", user_id_override: str = ""
) -> dict[str, object]:
    iid = str(item_id or "").strip()
    if not iid:
        return {"item_id": "", "detail": {}, "media_source_id": ""}

    try:
        detail = _get_item_detail_for_source(
            iid, media_source_id=media_source_id, user_id_override=user_id_override
        )
    except Exception:
        detail = {}

    item_type = str(detail.get("type") if isinstance(detail, dict) else "").strip().lower()
    if item_type not in ("series", "season"):
        return {
            "item_id": iid,
            "detail": detail if isinstance(detail, dict) else {},
            "media_source_id": _first_nonempty_str(
                [
                    str(media_source_id or "").strip(),
                    detail.get("media_source_id") if isinstance(detail, dict) else "",
                ]
            ),
        }

    series_id = ""
    season_id = ""
    season_number = None
    if item_type == "series":
        series_id = iid
    else:
        season_id = iid
        series_id = _first_nonempty_str(
            [
                detail.get("series_id") if isinstance(detail, dict) else "",
                detail.get("SeriesId") if isinstance(detail, dict) else "",
            ]
        )
        try:
            raw_season = detail.get("season_number") if isinstance(detail, dict) else None
            season_number = int(raw_season) if raw_season is not None else None
        except Exception:
            season_number = None

    if not series_id:
        raise HTTPException(
            status_code=404, detail=f"jellyfin {item_type} is not directly playable"
        )

    episodes_payload = jellyfin_receiver.list_series_episodes(
        series_id,
        season_id=season_id,
        season_number=season_number,
        user_id_override=user_id_override,
    )
    episode = first_playable_episode(episodes_payload)
    resolved_item_id = str(
        (episode.get("item_id") if isinstance(episode, dict) else "") or ""
    ).strip()
    if not resolved_item_id:
        raise HTTPException(
            status_code=404, detail=f"no playable episode available for jellyfin {item_type}"
        )

    resolved_detail = episode if isinstance(episode, dict) else {}
    if resolved_item_id != iid:
        try:
            fetched = (
                jellyfin_receiver.get_item_detail(
                    resolved_item_id, user_id_override=user_id_override
                )
                if user_id_override
                else jellyfin_receiver.get_item_detail(resolved_item_id)
            )
        except Exception:
            fetched = {}
        if isinstance(fetched, dict) and fetched:
            resolved_detail = fetched

    return {
        "item_id": resolved_item_id,
        "detail": resolved_detail if isinstance(resolved_detail, dict) else {},
        "media_source_id": _first_nonempty_str(
            [
                resolved_detail.get("media_source_id") if isinstance(resolved_detail, dict) else "",
                episode.get("media_source_id") if isinstance(episode, dict) else "",
                (str(media_source_id or "").strip() if resolved_item_id == iid else ""),
            ]
        ),
    }


def resolve_playback_item(
    item: dict[str, object],
    *,
    start_pos: float | None = None,
) -> dict[str, object]:
    """Resolve a deferred primary ``jellyfin.invalid`` sentinel item into a playable URL."""
    raw_url = str(item.get("url") or "").strip()
    parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(raw_url) or {}
    item_id = _first_nonempty_str(
        [
            item.get("jellyfin_item_id"),
            parsed_sentinel.get("item_id"),
        ]
    )
    media_source_id = _first_nonempty_str(
        [
            item.get("jellyfin_media_source_id"),
            parsed_sentinel.get("media_source_id"),
        ]
    )
    if not item_id:
        if media_identity.is_sentinel_media_url(raw_url) == "jellyfin":
            raise ValueError("jellyfin sentinel item is missing jellyfin_item_id")
        return dict(item)

    try:
        st = jellyfin_receiver.status() or {}
    except Exception:
        st = {}
    server_url = str((st if isinstance(st, dict) else {}).get("server_url") or "").strip()
    if not server_url:
        raise RuntimeError("Jellyfin server URL is not configured")
    auth_token = catalog_token()

    try:
        settings_snapshot = state.get_settings()
    except Exception:
        settings_snapshot = {}

    raw_uid = _first_nonempty_str(
        [
            item.get("jellyfin_controlling_user_id"),
            item.get("_jellyfin_metadata_user_id"),
        ]
    )
    user_id_override = raw_uid if jellyfin_receiver.is_server_user_id(raw_uid) else ""

    raw_audio = item.get("jellyfin_audio_stream_index")
    raw_sub = item.get("jellyfin_subtitle_stream_index")
    explicit_audio = (
        str(raw_audio).strip() if raw_audio is not None and str(raw_audio).strip() != "" else ""
    )
    explicit_sub = (
        str(raw_sub).strip() if raw_sub is not None and str(raw_sub).strip() != "" else ""
    )
    if explicit_audio == "" or explicit_sub == "":
        pref_audio, pref_sub = _preferred_indices_for_item(
            item_id,
            user_id_override=user_id_override,
            media_source_id=media_source_id,
        )
    else:
        pref_audio, pref_sub = "", ""
    audio_idx = explicit_audio if explicit_audio != "" else pref_audio
    sub_idx = explicit_sub if explicit_sub != "" else pref_sub

    source_url = build_item_stream_url(
        item_id,
        server_url=server_url,
        api_key=auth_token,
        media_source_id=media_source_id,
        audio_stream_index=audio_idx,
        subtitle_stream_index=sub_idx,
    )
    selected = select_playback_url(
        item_id=item_id,
        source_url=source_url,
        server_url=server_url,
        api_key=auth_token,
        media_source_id=media_source_id,
        audio_stream_index=audio_idx,
        subtitle_stream_index=sub_idx,
        settings=settings_snapshot if isinstance(settings_snapshot, dict) else {},
        user_id_override=user_id_override,
    )
    resolved_url = normalize_source_url(
        str(selected.get("url") or source_url),
        server_url=server_url,
        api_key=auth_token,
    )
    resolved_url = apply_stream_params(
        resolved_url,
        audio_stream_index=audio_idx,
        subtitle_stream_index=sub_idx,
    )
    final_mid = _first_nonempty_str(
        [
            str(selected.get("media_source_id") or "").strip(),
            extract_media_source_id_from_url(resolved_url),
            media_source_id,
        ]
    )
    resolved_url = apply_media_source_param(resolved_url, media_source_id=final_mid)
    if not resolved_url or media_identity.is_sentinel_media_url(resolved_url) == "jellyfin":
        raise RuntimeError("Jellyfin playback resolution did not produce a playable stream URL")
    play_session_id = _first_nonempty_str(
        [
            selected.get("play_session_id"),
            _extract_play_session_id_from_url(resolved_url),
        ]
    )

    out = dict(item)
    out.pop("_jellyfin_deferred_resolve", None)
    out["url"] = resolved_url
    out["provider"] = str(out.get("provider") or "jellyfin").strip().lower() or "jellyfin"
    out["jellyfin_item_id"] = item_id
    out["jellyfin_stream_mode"] = str(selected.get("mode") or "direct")
    out["jellyfin_stream_reason"] = str(selected.get("reason") or "")
    if final_mid:
        out["jellyfin_media_source_id"] = final_mid
    if play_session_id:
        out["jellyfin_play_session_id"] = play_session_id
    if audio_idx != "":
        out["jellyfin_audio_stream_index"] = audio_idx
    if sub_idx != "":
        out["jellyfin_subtitle_stream_index"] = sub_idx

    current_title = str(out.get("title") or "").strip()
    if (
        not current_title
        or current_title == raw_url
        or current_title.startswith("Jellyfin item ")
    ):
        try:
            meta = jellyfin_receiver.get_item_metadata(
                item_id,
                token_override=auth_token,
                server_url_override=server_url,
                user_id_override=user_id_override,
            )
        except Exception:
            meta = None
        if isinstance(meta, dict):
            m_title = str(meta.get("title") or "").strip()
            m_channel = str(meta.get("channel") or "").strip()
            m_thumb = str(meta.get("thumbnail") or "").strip()
            if m_title:
                out["title"] = m_title
            if m_channel and not out.get("channel"):
                out["channel"] = m_channel
            if m_thumb and not out.get("thumbnail"):
                out["thumbnail"] = m_thumb
                try:
                    attach_local_thumbnail(out)
                except Exception:
                    pass
            if (
                start_pos is None
                and out.get("resume_pos") is None
                and meta.get("resume_pos") is not None
            ):
                try:
                    out["resume_pos"] = float(meta["resume_pos"])
                except Exception:
                    pass
    if not str(out.get("title") or "").strip():
        out["title"] = f"Jellyfin item {item_id}"
    return out


def validate_external_item(
    item_id: str,
    *,
    media_type: str,
    tmdb_id: int,
) -> dict[str, object]:
    """Validate an external catalog reference against the active media server.

    The returned generation is an internal effect guard. Callers must pass the
    whole result to ``dispatch_external_item`` rather than publishing it.
    """
    iid = str(item_id or "").strip()
    kind = str(media_type or "").strip().lower()
    try:
        expected_tmdb = int(tmdb_id)
    except (TypeError, ValueError):
        return {}
    if (
        not _EXTERNAL_ITEM_ID_RE.fullmatch(iid)
        or kind not in _EXTERNAL_MEDIA_TYPES
        or expected_tmdb <= 0
    ):
        return {}
    status = jellyfin_receiver.status()
    if (
        not bool(status.get("enabled"))
        or not bool(status.get("running"))
        or not str(status.get("server_url") or "").strip()
    ):
        return {}
    generation = jellyfin_receiver.config_generation()
    try:
        detail = jellyfin_receiver.get_item_detail(iid)
        if isinstance(detail, dict) and detail and detail.get("tmdb_id") is None:
            detail = jellyfin_receiver.get_item_detail(iid, refresh=True)
    except Exception:
        return {}
    if jellyfin_receiver.config_generation() != generation or not isinstance(detail, dict):
        return {}
    try:
        actual_tmdb = int(detail.get("tmdb_id") or 0)
    except (TypeError, ValueError):
        return {}
    if (
        str(detail.get("type") or "").strip().lower() != _EXTERNAL_MEDIA_TYPES[kind]
        or actual_tmdb != expected_tmdb
    ):
        return {}
    return {
        "item_id": iid,
        "media_type": kind,
        "tmdb_id": expected_tmdb,
        "generation": generation,
    }


def dispatch_external_item(
    validated: dict[str, object],
    *,
    command: str,
    guard: Callable[[], bool] | None = None,
    caller_user_id: str = "",
) -> dict[str, object]:
    """Dispatch a previously validated item through the registered command sink."""
    item_id = str((validated or {}).get("item_id") or "").strip()
    selected = str(command or "").strip().lower()
    try:
        generation = int((validated or {}).get("generation"))
    except (TypeError, ValueError):
        generation = -1
    if not _EXTERNAL_ITEM_ID_RE.fullmatch(item_id) or selected not in _EXTERNAL_PLAY_COMMANDS:
        raise ValueError("invalid validated Jellyfin playback action")

    def still_current() -> bool:
        if jellyfin_receiver.config_generation() != generation:
            return False
        if guard is None:
            return True
        try:
            return bool(guard())
        except Exception:
            return False

    if generation < 0 or not still_current():
        return {"ok": False, "reason": "config_changed"}
    payload: dict[str, object] = {
        "ItemId": item_id,
        "PlayCommand": _EXTERNAL_PLAY_COMMANDS[selected],
    }
    clean_caller_uid = str(caller_user_id or "").strip()
    if clean_caller_uid and jellyfin_receiver.is_server_user_id(clean_caller_uid):
        payload["ControllingUserId"] = clean_caller_uid
    dispatch_fn = jellyfin_receiver.dispatch_command
    try:
        params = inspect.signature(dispatch_fn).parameters
        accepts_source = "command_source" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except Exception:
        accepts_source = False
    if accepts_source:
        result = dispatch_fn(
            "Play",
            payload,
            guard=still_current,
            command_source="seerr_caller",
        )
    else:
        result = dispatch_fn(
            "Play",
            payload,
            guard=still_current,
        )
    return dict(result) if isinstance(result, dict) else {"ok": bool(result)}


def _normalize_optional_stream_index(
    raw: object, *, allow_off: bool = False, field_name: str = "stream_index"
) -> str:
    text = str(raw if raw is not None else "").strip()
    if not text:
        return ""
    if allow_off and text.lower() in {"off", "none", "disabled", "no"}:
        return "-1"
    try:
        parsed = int(text)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"invalid {field_name}") from None
    if parsed < (-1 if allow_off else 0):
        raise HTTPException(status_code=400, detail=f"invalid {field_name}")
    return str(parsed)


def perform_item_action(
    item_id: str,
    command: str = "play_now",
    *,
    resume_pos: float | None = None,
    media_source_id: str = "",
    audio_stream_index: str | int | None = None,
    subtitle_stream_index: str | int | None = None,
) -> dict[str, object]:
    """Product entrypoint for catalog/UI item actions without importing routes."""
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")):
        raise HTTPException(status_code=503, detail="jellyfin integration disabled")
    if not bool(st.get("running")):
        raise HTTPException(status_code=503, detail="jellyfin integration not running")
    if not str(st.get("server_url") or "").strip():
        raise HTTPException(status_code=400, detail="jellyfin server_url not configured")
    if "catalog_ready" in st and not bool(st.get("catalog_ready")):
        raise HTTPException(
            status_code=503,
            detail=str(st.get("catalog_reason") or "jellyfin catalog is not ready"),
        )

    iid = str(item_id or "").strip()
    if not iid:
        raise HTTPException(status_code=400, detail="item_id is required")
    cmd = str(command or "play_now").strip().lower()
    if cmd not in {"play_now", "play_next", "play_last", "resume"}:
        raise HTTPException(status_code=400, detail="unsupported command")

    mid = str(media_source_id or "").strip()
    aidx = _normalize_optional_stream_index(
        audio_stream_index, allow_off=False, field_name="audio_stream_index"
    )
    sidx = _normalize_optional_stream_index(
        subtitle_stream_index, allow_off=True, field_name="subtitle_stream_index"
    )

    payload: dict[str, object] = {"ItemId": iid, "PlayCommand": "PlayNow"}
    if cmd == "play_next":
        payload["PlayCommand"] = "PlayNext"
    elif cmd == "play_last":
        payload["PlayCommand"] = "PlayLast"
    elif cmd == "resume":
        payload["PlayCommand"] = "Resume"
    if mid:
        payload["MediaSourceId"] = mid
    if aidx != "":
        payload["AudioStreamIndex"] = int(aidx)
    if sidx != "":
        payload["SubtitleStreamIndex"] = int(sidx)

    start_pos: float | None = None
    if cmd == "resume":
        if resume_pos is not None:
            try:
                rp = float(resume_pos)
                if rp > 0:
                    start_pos = rp
            except Exception:
                start_pos = None
        if start_pos is None:
            try:
                meta = _get_item_detail_for_source(iid, media_source_id=mid)
                rp2 = (
                    float(meta.get("resume_pos"))
                    if isinstance(meta, dict) and meta.get("resume_pos") is not None
                    else None
                )
                if rp2 is not None and rp2 > 0:
                    start_pos = rp2
            except Exception:
                start_pos = None

    if should_suppress_duplicate_ui_action(cmd, iid, start_pos):
        return {
            "ok": True,
            "action": "ui_suppressed",
            "suppressed_duplicate_ui_action": True,
            "ui_command": cmd,
            "item_id": iid,
            "resolved_resume_pos": start_pos,
        }

    dispatch_payload = dict(payload)
    if start_pos is not None:
        dispatch_payload["_start_pos"] = start_pos

    generation = jellyfin_receiver.config_generation()

    def still_current() -> bool:
        return jellyfin_receiver.config_generation() == generation

    try:
        result = jellyfin_receiver.dispatch_command(
            "Play",
            dispatch_payload,
            guard=still_current,
            cast_scope=False,
        )
    except TypeError:
        result = jellyfin_receiver.dispatch_command(
            "Play",
            dispatch_payload,
            guard=still_current,
        )
    out = dict(result) if isinstance(result, dict) else {"ok": bool(result)}
    out["ui_command"] = cmd
    out["item_id"] = iid
    out["resolved_resume_pos"] = start_pos
    return out


def _normalize_lang_pref(raw: str) -> str:
    text = str(raw or "").strip().lower().replace("_", "-")
    if "," in text:
        text = text.split(",", 1)[0].strip()
    return text


def _language_aliases(raw: str) -> set[str]:
    return media_lang_aliases(raw)


def _language_matches(pref: str, candidate: str) -> bool:
    return media_lang_matches(pref, candidate)


def _effective_audio_lang_list(settings: dict | None = None) -> list[str]:
    s = settings if isinstance(settings, dict) else (
        state.get_settings() if hasattr(state, "get_settings") else {}
    )
    if not isinstance(s, dict):
        s = {}
    effective = normalize_media_lang_list(
        s.get("jellyfin_audio_lang"), allow_off=False
    ) or normalize_media_lang_list(s.get("audio_lang"), allow_off=False)
    tags, _ = parse_media_lang_priority(effective, allow_off=False)
    return tags


def _effective_sub_lang_pref(settings: dict | None = None) -> tuple[list[str], bool]:
    s = settings if isinstance(settings, dict) else (
        state.get_settings() if hasattr(state, "get_settings") else {}
    )
    if not isinstance(s, dict):
        s = {}
    jf_sub = normalize_media_lang_list(s.get("jellyfin_sub_lang"), allow_off=True)
    effective = jf_sub or normalize_media_lang_list(s.get("sub_lang"), allow_off=True)
    return parse_media_lang_priority(effective, allow_off=True)


def _select_preferred_stream_index(streams: object, pref_tags: list[str]) -> str:
    """Pick the best matching stream index respecting ordered language priority."""
    if not pref_tags or not isinstance(streams, list):
        return ""
    for pref_tag in pref_tags:
        best_idx = ""
        best_rank = 0
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            raw_lang = str(stream.get("language") or "")
            rank = media_lang_match_rank(pref_tag, raw_lang)
            if rank <= best_rank:
                continue
            try:
                candidate_idx = str(int(stream.get("index")))
            except Exception:
                continue
            best_rank = rank
            best_idx = candidate_idx
            if best_rank >= 3:
                return best_idx
        if best_idx != "":
            return best_idx
    return ""


def preferred_stream_indices(
    item_id: str,
    *,
    user_id_override: str = "",
    media_source_id: str = "",
) -> tuple[str, str]:
    iid = str(item_id or "").strip()
    if not iid:
        return "", ""
    settings = state.get_settings() if hasattr(state, "get_settings") else {}
    audio_tags = _effective_audio_lang_list(settings)
    sub_tags, sub_off = _effective_sub_lang_pref(settings)
    if not audio_tags and not sub_tags and not sub_off:
        return "", ""
    try:
        detail = _get_item_detail_for_source(
            iid, media_source_id=media_source_id, user_id_override=user_id_override
        )
    except Exception:
        detail = {}
    return _indices_from_detail(detail, audio_tags, sub_tags, sub_off)


def _indices_from_detail(
    detail: dict, audio_tags: list[str], sub_tags: list[str], sub_off: bool
) -> tuple[str, str]:
    audio_streams = detail.get("audio_streams") if isinstance(detail, dict) else []
    subtitle_streams = detail.get("subtitle_streams") if isinstance(detail, dict) else []
    audio_idx = _select_preferred_stream_index(audio_streams, audio_tags)
    sub_idx = "-1" if sub_off else _select_preferred_stream_index(subtitle_streams, sub_tags)
    return audio_idx, sub_idx


def _preferred_indices_for_item(
    item_id: str,
    *,
    user_id_override: str = "",
    media_source_id: str = "",
) -> tuple[str, str]:
    uid = str(user_id_override or "").strip()
    mid = str(media_source_id or "").strip()
    if mid:
        try:
            if uid:
                return preferred_stream_indices(
                    item_id, user_id_override=uid, media_source_id=mid
                )
            return preferred_stream_indices(item_id, media_source_id=mid)
        except TypeError:
            pass
    if uid:
        return preferred_stream_indices(item_id, user_id_override=uid)
    return preferred_stream_indices(item_id)


def retarget_queue_stream_preferences() -> int:
    """Best-effort: rewrite queued Jellyfin URLs using current language prefs."""
    with state.QUEUE_LOCK:
        state.ensure_queue_item_ids(state.QUEUE)
        snapshot = [dict(entry) if isinstance(entry, dict) else entry for entry in state.QUEUE]
    if not snapshot:
        return 0

    try:
        settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else {}
    except Exception:
        settings_snapshot = {}
    if not isinstance(settings_snapshot, dict):
        settings_snapshot = {}
    mode = effective_playback_mode(settings_snapshot)
    try:
        st = jellyfin_receiver.status()
    except Exception:
        st = {}
    configured_server_url = _active_configured_server_url(st)
    configured_token = catalog_token()

    updates: dict[str, tuple[str, str, str, str, str, str, str, str]] = {}
    for entry in snapshot:
        if not isinstance(entry, dict):
            continue
        raw_url = str(entry.get("url") or "").strip()
        if not raw_url:
            continue
        provider = str(entry.get("provider") or "").strip().lower()
        item_id = str(entry.get("jellyfin_item_id") or "").strip()
        if not item_id:
            item_id = extract_item_id_from_url_raw(raw_url)
        if provider != "jellyfin" and not item_id:
            continue
        if not _belongs_to_primary_jellyfin(entry, configured_server_url=configured_server_url):
            continue
        is_sentinel_entry = media_identity.is_sentinel_media_url(raw_url) == "jellyfin"
        entry_origin = "" if is_sentinel_entry else url_origin(raw_url)
        same_cfg_origin = not entry_origin or (
            bool(configured_server_url) and _same_origin(entry_origin, configured_server_url)
        )
        media_source_id = _first_nonempty_str(
            [
                str(entry.get("jellyfin_media_source_id") or "").strip(),
                extract_media_source_id_from_url(raw_url),
            ]
        )
        raw_entry_uid = _first_nonempty_str(
            [
                entry.get("jellyfin_controlling_user_id"),
                entry.get("_jellyfin_metadata_user_id"),
            ]
        )
        entry_user_id = (
            raw_entry_uid
            if same_cfg_origin and jellyfin_receiver.is_server_user_id(raw_entry_uid)
            else ""
        )
        pref_audio_idx, pref_sub_idx = (
            _preferred_indices_for_item(
                item_id,
                user_id_override=entry_user_id,
                media_source_id=media_source_id,
            )
            if item_id
            else ("", "")
        )
        if pref_audio_idx == "" and pref_sub_idx == "":
            continue
        if is_sentinel_entry:
            next_url = raw_url
        else:
            next_url = apply_stream_params(
                raw_url,
                audio_stream_index=pref_audio_idx,
                subtitle_stream_index=pref_sub_idx,
            )
            next_url = apply_media_source_param(next_url, media_source_id=media_source_id)
        next_mode = str(entry.get("jellyfin_stream_mode") or "").strip()
        next_reason = str(entry.get("jellyfin_stream_reason") or "").strip()

        if (
            not is_sentinel_entry
            and same_cfg_origin
            and item_id
            and "static=true" in raw_url.lower()
            and mode in {"auto", "transcode"}
        ):
            detail_lookup: dict[str, object] = {}
            try:
                detail_lookup = _get_item_detail_for_source(
                    item_id,
                    media_source_id=media_source_id,
                    user_id_override=entry_user_id,
                )
            except Exception:
                detail_lookup = {}
            server_base = configured_server_url or entry_origin
            api_tok = (
                (configured_token if same_cfg_origin else "")
                or _extract_api_key_from_url(raw_url)
            )
            if server_base and (mode == "transcode" or (isinstance(detail_lookup, dict) and detail_lookup)):
                try:
                    selected_q = select_playback_url(
                        item_id=item_id,
                        source_url=next_url,
                        server_url=server_base,
                        api_key=api_tok,
                        media_source_id=media_source_id,
                        audio_stream_index=pref_audio_idx,
                        subtitle_stream_index=pref_sub_idx,
                        settings=settings_snapshot,
                        user_id_override=entry_user_id,
                    )
                except Exception:
                    selected_q = {}
                sel_url = str((selected_q or {}).get("url") or "").strip()
                if sel_url:
                    next_url = normalize_source_url(
                        sel_url, server_url=server_base, api_key=api_tok
                    )
                    next_url = apply_stream_params(
                        next_url,
                        audio_stream_index=pref_audio_idx,
                        subtitle_stream_index=pref_sub_idx,
                    )
                    media_source_id = _first_nonempty_str(
                        [
                            str((selected_q or {}).get("media_source_id") or "").strip(),
                            extract_media_source_id_from_url(next_url),
                            media_source_id,
                        ]
                    )
                    next_url = apply_media_source_param(next_url, media_source_id=media_source_id)
                    next_mode = str((selected_q or {}).get("mode") or next_mode)
                    next_reason = str((selected_q or {}).get("reason") or next_reason)

        if next_url and (
            next_url != raw_url
            or (
                pref_audio_idx != ""
                and str(entry.get("jellyfin_audio_stream_index") or "") != pref_audio_idx
            )
            or (
                pref_sub_idx != ""
                and str(entry.get("jellyfin_subtitle_stream_index") or "") != pref_sub_idx
            )
        ):
            updates[state.queue_item_id(entry)] = (
                raw_url,
                next_url,
                item_id,
                pref_audio_idx,
                pref_sub_idx,
                media_source_id,
                next_mode,
                next_reason,
            )

    if not updates:
        return 0

    changed = 0
    with state.QUEUE_LOCK:
        for i, entry in enumerate(state.QUEUE):
            update = updates.get(state.queue_item_id(entry))
            if not update or str(entry.get("url") or "").strip() != update[0]:
                continue
            out_entry = dict(entry)
            out_entry["url"] = update[1]
            if update[2]:
                out_entry["jellyfin_item_id"] = update[2]
            if update[3] != "":
                out_entry["jellyfin_audio_stream_index"] = update[3]
            if update[4] != "":
                out_entry["jellyfin_subtitle_stream_index"] = update[4]
            if update[5]:
                out_entry["jellyfin_media_source_id"] = update[5]
            if update[6]:
                out_entry["jellyfin_stream_mode"] = update[6]
            if update[7]:
                out_entry["jellyfin_stream_reason"] = update[7]
            state.QUEUE[i] = out_entry
            changed += 1
    if not changed:
        logger.info("queue_preferences_publish_skipped reason=queue_changed")
        return 0
    try:
        state.persist_queue()
    except Exception:
        pass
    try:
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    return changed


def _is_generic_playback_title(title: object, url: object) -> bool:
    t = str(title or "").strip()
    if not t:
        return True
    low = t.lower()
    if low in {
        "stream",
        "download",
        "video",
        "playback",
        "master",
        "master.m3u8",
        "main",
        "main.m3u8",
    }:
        return True
    u = str(url or "").strip()
    if u and t == u:
        return True
    return False


def merge_playback_metadata(now: dict, enriched: dict) -> dict:
    out = dict(now)
    provider = str(enriched.get("provider") or "").strip().lower()
    if provider == "jellyfin" and str(out.get("provider") or "").strip().lower() != "jellyfin":
        out["provider"] = "jellyfin"

    if enriched.get("title") and _is_generic_playback_title(out.get("title"), out.get("url")):
        out["title"] = enriched.get("title")

    if enriched.get("channel") and not out.get("channel"):
        out["channel"] = enriched.get("channel")
    if enriched.get("thumbnail") and not out.get("thumbnail"):
        out["thumbnail"] = enriched.get("thumbnail")
    if enriched.get("thumbnail_local") and not out.get("thumbnail_local"):
        out["thumbnail_local"] = enriched.get("thumbnail_local")

    # Keep canonical Jellyfin identifiers from enriched metadata when present.
    if enriched.get("jellyfin_item_id"):
        out["jellyfin_item_id"] = enriched.get("jellyfin_item_id")
    if enriched.get("jellyfin_media_source_id"):
        out["jellyfin_media_source_id"] = enriched.get("jellyfin_media_source_id")
    if enriched.get("jellyfin_controlling_user_id"):
        out["jellyfin_controlling_user_id"] = enriched.get("jellyfin_controlling_user_id")
    if enriched.get("_jellyfin_metadata_user_id"):
        out["_jellyfin_metadata_user_id"] = enriched.get("_jellyfin_metadata_user_id")
    return out


def enrich_now_stream_metadata(
    now: dict,
    *,
    detail: dict | None = None,
    audio_stream_index: str | int | None = "",
    subtitle_stream_index: str | int | None = "",
    sample_runtime: bool = True,
) -> dict:
    out = dict(now or {})
    meta = detail if isinstance(detail, dict) else {}
    has_audio_streams = isinstance(meta.get("audio_streams"), list)
    has_subtitle_streams = isinstance(meta.get("subtitle_streams"), list)
    audio_streams = meta.get("audio_streams") if has_audio_streams else []
    subtitle_streams = meta.get("subtitle_streams") if has_subtitle_streams else []
    if has_audio_streams:
        out["audio_streams"] = audio_streams
    if has_subtitle_streams:
        out["subtitle_streams"] = subtitle_streams

    raw_audio_idx = (
        audio_stream_index
        if audio_stream_index is not None and str(audio_stream_index).strip() != ""
        else out.get("jellyfin_audio_stream_index")
    )
    selected_audio = "" if raw_audio_idx is None else str(raw_audio_idx).strip()
    if not selected_audio:
        selected_audio = extract_audio_stream_index_from_url(str(out.get("url") or ""))
    raw_sub_idx = (
        subtitle_stream_index
        if subtitle_stream_index is not None and str(subtitle_stream_index).strip() != ""
        else out.get("jellyfin_subtitle_stream_index")
    )
    selected_sub = "" if raw_sub_idx is None else str(raw_sub_idx).strip()
    if not selected_sub:
        selected_sub = extract_subtitle_stream_index_from_url(str(out.get("url") or ""))

    # Server conversions renumber demux streams. Keep the original selected
    # stream indexes rather than mistaking output index 1 for source index 1.
    original_stream_layout = not server_selects_tracks(out) and sample_runtime
    if original_stream_layout and isinstance(audio_streams, list) and audio_streams:
        try:
            runtime_a_idx, _ = runtime_selected_audio_stream(audio_streams)
            if runtime_a_idx is not None:
                selected_audio = str(runtime_a_idx)
        except Exception:
            pass

    if original_stream_layout and isinstance(subtitle_streams, list) and subtitle_streams:
        try:
            runtime_s_idx, _, s_off = runtime_selected_subtitle_stream(subtitle_streams)
            if s_off:
                selected_sub = "-1"
            elif runtime_s_idx is not None:
                selected_sub = str(runtime_s_idx)
        except Exception:
            pass

    selected_audio_lang = ""
    if isinstance(audio_streams, list):
        target_idx = None
        try:
            target_idx = int(selected_audio) if selected_audio != "" else None
        except Exception:
            target_idx = None
        if target_idx is not None:
            for row in audio_streams:
                if not isinstance(row, dict):
                    continue
                try:
                    if int(row.get("index")) == target_idx:
                        selected_audio_lang = str(row.get("language") or "").strip()
                        break
                except Exception:
                    continue
        if not selected_audio_lang:
            for row in audio_streams:
                if (
                    isinstance(row, dict)
                    and bool(row.get("is_default"))
                    and str(row.get("language") or "").strip()
                ):
                    selected_audio_lang = str(row.get("language") or "").strip()
                    break

    selected_sub_lang = "off" if selected_sub == "-1" else ""
    if isinstance(subtitle_streams, list) and selected_sub != "-1":
        target_sub_idx = None
        try:
            target_sub_idx = int(selected_sub) if selected_sub != "" else None
        except Exception:
            target_sub_idx = None
        if target_sub_idx is not None:
            for row in subtitle_streams:
                if not isinstance(row, dict):
                    continue
                try:
                    if int(row.get("index")) == target_sub_idx:
                        selected_sub_lang = str(row.get("language") or "").strip()
                        break
                except Exception:
                    continue
        if not selected_sub_lang:
            for row in subtitle_streams:
                if (
                    isinstance(row, dict)
                    and bool(row.get("is_default"))
                    and str(row.get("language") or "").strip()
                ):
                    selected_sub_lang = str(row.get("language") or "").strip()
                    break

    if selected_audio != "":
        out["jellyfin_audio_stream_index"] = selected_audio
    if selected_sub != "":
        out["jellyfin_subtitle_stream_index"] = selected_sub

    out["audio_language"] = (
        selected_audio_lang
        or str(meta.get("audio_language") or out.get("audio_language") or "").strip()
    )
    out["subtitle_language"] = (
        selected_sub_lang
        or str(meta.get("subtitle_language") or out.get("subtitle_language") or "").strip()
    )
    out["jellyfin_audio_language"] = str(out.get("audio_language") or "").strip()
    out["jellyfin_subtitle_language"] = str(out.get("subtitle_language") or "").strip()
    return out


def _mpv_track_matches_stream_index(row: dict, stream_index: int | None) -> bool:
    """Return whether an mpv track is the given Jellyfin source stream.

    ``ff-index`` is authoritative; ``src-id`` (a one-based demuxer id) only stands
    in when mpv does not report one.
    """
    if stream_index is None or (row.get("external") and track_type_is_subtitle(row.get("type"))):
        return False
    for key, offset in (("ff-index", 0), ("src-id", 1)):
        try:
            return int(row.get(key)) - offset == stream_index
        except (TypeError, ValueError):
            continue
    return False


def _try_set_mpv_track(
    *,
    kind: Literal["audio", "subtitle"],
    language: str = "",
    display: str = "",
    preferred_stream_index: int | None = None,
    sampled_tracks: object = _UNSET,
    off: bool = False,
) -> bool:
    is_subtitle = kind == "subtitle"
    prop_name = "sid" if is_subtitle else "aid"
    matches_type = (
        track_type_is_subtitle
        if is_subtitle
        else (lambda t: str(t or "").strip().lower() == "audio")
    )
    if is_subtitle and off:
        try:
            player.disable_live_subtitle_track()
            return True
        except HTTPException as exc:
            if exc.status_code == 409:
                raise
            return False
        except Exception:
            return False

    target_langs, _ = parse_media_lang_priority(language, allow_off=False)
    target_display = str(display or "").strip().lower()
    target_display_tokens = [
        tok for tok in re.split(r"[^a-z0-9]+", target_display) if len(tok) >= 3
    ]
    intent = player.current_playback_intent()
    try:
        track_list = player.mpv_get("track-list") if sampled_tracks is _UNSET else sampled_tracks
    except Exception:
        track_list = None
    if not isinstance(track_list, list):
        return False

    candidates: list[tuple[bool, int, int]] = []
    for idx, row in enumerate(track_list):
        if not isinstance(row, dict) or not matches_type(row.get("type")):
            continue
        tid = track_id(row.get("id"))
        if tid is None:
            continue
        lang = _normalize_lang_pref(str(row.get("lang") or row.get("language") or ""))
        title = str(row.get("title") or row.get("name") or "").strip().lower()
        score = 0
        exact_stream = _mpv_track_matches_stream_index(row, preferred_stream_index)
        if target_langs:
            for rank, pref_tag in enumerate(target_langs):
                match_rank = media_lang_match_rank(pref_tag, lang)
                if match_rank > 0:
                    score += 6 + max(1, 8 - rank) * 4 + match_rank
                    break
        if target_display and title:
            if target_display in title or title in target_display:
                score += 4
            elif target_display_tokens:
                token_hits = sum(1 for tok in target_display_tokens if tok in title)
                score += min(3, token_hits)
        if not exact_stream and score <= 0:
            continue
        # The requested stream outranks any language or title score: Jellyfin and
        # mpv can disagree about a track's tags. Stable tie-break by track order.
        candidates.append((exact_stream, score * 1000 - idx, tid))
    if not candidates:
        return False
    candidates.sort(reverse=True)
    selected_tid = int(candidates[0][2])
    if not player.playback_intent_current(intent):
        return False

    try:
        if is_subtitle:
            player.enable_live_subtitle_track(selected_tid)
        else:
            player.mpv_set(prop_name, selected_tid)
    except HTTPException as exc:
        if exc.status_code == 409:
            raise
        return False
    except Exception:
        return False

    # Confirm selection if possible.
    try:
        updated = player.mpv_get_many(["track-list"], fresh=True).get("track-list")
    except Exception:
        updated = None
    if isinstance(updated, list):
        for row in updated:
            if not isinstance(row, dict) or not matches_type(row.get("type")):
                continue
            if not bool(row.get("selected")):
                continue
            if preferred_stream_index is not None:
                # A language or title match would report success for the wrong track.
                if _mpv_track_matches_stream_index(row, preferred_stream_index):
                    return True
                continue
            lang = _normalize_lang_pref(str(row.get("lang") or row.get("language") or ""))
            title = str(row.get("title") or row.get("name") or "").strip().lower()
            if target_langs and any(_language_matches(pref_tag, lang) for pref_tag in target_langs):
                return True
            if target_display and target_display in title:
                return True
    return False


def try_set_mpv_audio_track(
    *,
    language: str = "",
    display: str = "",
    preferred_stream_index: int | None = None,
    sampled_tracks: object = _UNSET,
) -> bool:
    return _try_set_mpv_track(
        kind="audio",
        language=language,
        display=display,
        preferred_stream_index=preferred_stream_index,
        sampled_tracks=sampled_tracks,
    )


def try_set_mpv_subtitle_track(
    *,
    language: str = "",
    display: str = "",
    preferred_stream_index: int | None = None,
    sampled_tracks: object = _UNSET,
    off: bool = False,
) -> bool:
    return _try_set_mpv_track(
        kind="subtitle",
        language=language,
        display=display,
        preferred_stream_index=preferred_stream_index,
        sampled_tracks=sampled_tracks,
        off=off,
    )


def apply_startup_stream_tracks(
    *,
    audio_stream_index: int | str | None = None,
    audio_language: str = "",
    subtitle_stream_index: int | str | None = None,
    subtitle_language: str = "",
    max_retries: int = 15,
    delay_sec: float = 0.1,
    run_async: bool = True,
    expected_item_id: str = "",
    playback_intent: int | None = None,
) -> None:
    """Best-effort track selection owned by one playback generation."""
    intent = player.current_playback_intent() if playback_intent is None else playback_intent
    expected_id = canonical_item_id(expected_item_id)

    def _current_item() -> dict | None:
        cur = state.NOW_PLAYING
        if not isinstance(cur, dict):
            return None
        if expected_id and canonical_item_id(cur.get("jellyfin_item_id")) != expected_id:
            return None
        return cur

    def _needs_stream_detail(cur: dict | None) -> bool:
        if not isinstance(cur, dict):
            return False
        if not _belongs_to_primary_jellyfin(cur):
            return False
        return not isinstance(cur.get("audio_streams"), list) or not isinstance(
            cur.get("subtitle_streams"), list
        )

    cur_snapshot = _current_item() or {}
    cur_url = str(cur_snapshot.get("url") or "").strip()
    if audio_stream_index is None or str(audio_stream_index).strip() == "":
        extracted_audio = extract_audio_stream_index_from_url(cur_url)
        if extracted_audio:
            audio_stream_index = extracted_audio
    if subtitle_stream_index is None or str(subtitle_stream_index).strip() == "":
        extracted_sub = extract_subtitle_stream_index_from_url(cur_url)
        if extracted_sub:
            subtitle_stream_index = extracted_sub

    target_audio_idx: int | None = None
    if audio_stream_index is not None and str(audio_stream_index).strip() not in (
        "",
        "auto",
        "none",
    ):
        try:
            target_audio_idx = int(audio_stream_index)
        except Exception:
            target_audio_idx = None

    target_sub_idx: int | None = None
    sub_off = False
    if subtitle_stream_index is not None:
        sub_str = str(subtitle_stream_index).strip().lower()
        if sub_str in ("-1", "none", "off", "no", "disabled"):
            sub_off = True
        else:
            try:
                target_sub_idx = int(subtitle_stream_index)
            except Exception:
                target_sub_idx = None

    target_audio_lang = str(audio_language or "").strip()
    target_sub_lang = str(subtitle_language or "").strip()

    if not target_audio_lang and target_audio_idx is None:
        try:
            s = state.get_settings()
        except Exception:
            s = {}
        target_audio_lang = ",".join(_effective_audio_lang_list(s))

    if not target_sub_lang and target_sub_idx is None and not sub_off:
        try:
            s = state.get_settings()
        except Exception:
            s = {}
        sub_tags, pref_sub_off = _effective_sub_lang_pref(s)
        if pref_sub_off:
            sub_off = True
        else:
            target_sub_lang = ",".join(sub_tags)

    has_track_target = not (
        target_audio_idx is None
        and not target_audio_lang
        and target_sub_idx is None
        and not target_sub_lang
        and not sub_off
    )
    if not has_track_target and not _needs_stream_detail(cur_snapshot):
        return

    def _fetch_stream_detail(cur: dict | None) -> dict:
        if not _needs_stream_detail(cur):
            return cur if isinstance(cur, dict) else {}
        item_id_for_detail = str(
            (cur or {}).get("jellyfin_item_id") or expected_item_id or ""
        ).strip()
        if not item_id_for_detail:
            return cur if isinstance(cur, dict) else {}
        user_id = _first_nonempty_str(
            [
                (cur or {}).get("jellyfin_controlling_user_id"),
                (cur or {}).get("_jellyfin_metadata_user_id"),
            ]
        )
        media_source_id_for_detail = str(
            (cur or {}).get("jellyfin_media_source_id")
            or extract_media_source_id_from_url(str((cur or {}).get("url") or ""))
            or ""
        ).strip()
        try:
            fetched = _get_item_detail_for_source(
                item_id_for_detail,
                media_source_id=media_source_id_for_detail,
                user_id_override=user_id,
            )
        except Exception:
            fetched = {}
        if isinstance(fetched, dict) and fetched:
            merged = dict(cur or {})
            for key in ("audio_streams", "subtitle_streams", "audio_language", "subtitle_language"):
                if key in fetched and key not in merged:
                    merged[key] = fetched[key]
            return merged
        return cur if isinstance(cur, dict) else {}

    def _apply(detail_source: dict | None = None, *, select_tracks: bool = True) -> None:
        cur = _current_item()
        if cur is None or not player.playback_intent_current(intent):
            return
        converted = server_selects_tracks(cur)
        if converted and not _needs_stream_detail(cur):
            return
        # The server has already selected/remapped tracks for conversions.
        if select_tracks and not converted:
            if target_audio_idx is not None or target_audio_lang:
                try_set_mpv_audio_track(
                    preferred_stream_index=target_audio_idx,
                    language=target_audio_lang,
                )
            if not player.playback_intent_current(intent) or _current_item() is not cur:
                return
            if sub_off:
                try_set_mpv_subtitle_track(off=True)
            elif target_sub_idx is not None or target_sub_lang:
                try_set_mpv_subtitle_track(
                    preferred_stream_index=target_sub_idx,
                    language=target_sub_lang,
                )
        detail_for_enrich = dict(cur)
        if isinstance(detail_source, dict):
            for key in ("audio_streams", "subtitle_streams", "audio_language", "subtitle_language"):
                if key in detail_source and key not in detail_for_enrich:
                    detail_for_enrich[key] = detail_source[key]
        updated_now = enrich_now_stream_metadata(
            dict(cur),
            detail=detail_for_enrich,
            audio_stream_index=target_audio_idx if select_tracks else None,
            subtitle_stream_index=("-1" if sub_off else target_sub_idx) if select_tracks else None,
        )
        # Selection and runtime enrichment can wait on mpv. Only commit the
        # result if the startup item is still current after those reads.
        def publish():
            if _current_item() is cur:
                playback_service.update_now_playing(updated_now, persist=False)

        if player.apply_playback_intent(intent, publish):
            state.persist_session()

    def _worker() -> None:
        want_audio = target_audio_idx is not None or bool(target_audio_lang)
        want_sub = target_sub_idx is not None or bool(target_sub_lang) or sub_off
        for attempt in range(max_retries):
            cur_live = _current_item()
            if not player.playback_intent_current(intent) or cur_live is None:
                return
            try:
                tl = player.mpv_get("track-list")
            except Exception:
                tl = None
            has_audio_track = isinstance(tl, list) and any(
                isinstance(t, dict) and str(t.get("type") or "").strip().lower() == "audio"
                for t in tl
            )
            has_sub_track = isinstance(tl, list) and any(
                isinstance(t, dict)
                and str(t.get("type") or "").strip().lower() in {"sub", "subtitle"}
                for t in tl
            )
            has_video_track = isinstance(tl, list) and any(
                isinstance(t, dict) and str(t.get("type") or "").strip().lower() == "video"
                for t in tl
            )
            known_no_audio = isinstance(cur_live.get("audio_streams"), list) and (
                len(cur_live.get("audio_streams") or []) == 0
            )
            tracks_ready = has_audio_track or (
                isinstance(tl, list)
                and (has_sub_track or has_video_track)
                and (
                    known_no_audio
                    or (want_sub and not want_audio)
                    or (not want_audio and not want_sub)
                    or (attempt + 1 >= max_retries)
                )
            )
            if tracks_ready:
                if not player.playback_intent_current(intent) or _current_item() is None:
                    return
                # Apply startup choices before network metadata work. After the
                # fetch, enrichment must use current selections rather than
                # replaying startup choices over an in-place user track switch.
                try:
                    _apply()
                except Exception:
                    logger.debug("jellyfin_startup_tracks_failed", exc_info=True)
                _enrich_missing_detail()
                return
            time.sleep(delay_sec)
        _enrich_missing_detail()

    def _enrich_missing_detail() -> None:
        if not player.playback_intent_current(intent):
            return
        cur_after = _current_item()
        if cur_after is None or not _needs_stream_detail(cur_after):
            return
        detail_source = _fetch_stream_detail(cur_after)
        if not isinstance(detail_source.get("audio_streams"), list) and not isinstance(
            detail_source.get("subtitle_streams"), list
        ):
            return
        try:
            _apply(detail_source, select_tracks=False)
        except Exception:
            logger.debug("jellyfin_startup_tracks_failed", exc_info=True)

    if run_async:
        try:
            threading.Thread(
                target=_worker, daemon=True, name="relaytv-jellyfin-stream-tracks"
            ).start()
        except Exception:
            _worker()
    else:
        _worker()


def _match_runtime_selected_stream(
    streams: list[dict[str, object]],
    track_list: object,
    *,
    kind: Literal["audio", "subtitle"],
) -> tuple[int | None, str]:
    if not isinstance(track_list, list):
        return None, ""
    matches_type = (
        track_type_is_subtitle
        if kind == "subtitle"
        else (lambda t: str(t or "").strip().lower() == "audio")
    )
    selected: dict[str, object] | None = None
    for row in track_list:
        if not isinstance(row, dict) or not matches_type(row.get("type")):
            continue
        if bool(row.get("selected")):
            selected = row
            break
    if not isinstance(selected, dict):
        return None, ""

    selected_lang = _normalize_lang_pref(
        str(selected.get("lang") or selected.get("language") or "")
    )
    selected_title = str(selected.get("title") or selected.get("name") or "").strip().lower()
    selected_title_tokens = [
        tok for tok in re.split(r"[^a-z0-9]+", selected_title) if len(tok) >= 3
    ]

    try:
        ff_index = int(selected.get("ff-index"))
    except Exception:
        ff_index = None
    try:
        src_id = int(selected.get("src-id"))
    except Exception:
        src_id = None

    if kind == "subtitle" and selected.get("external"):
        ff_index = src_id = None
        streams = [s for s in streams if isinstance(s, dict) and s.get("is_external")]
    if ff_index is not None:
        for row in streams:
            if not isinstance(row, dict):
                continue
            try:
                if int(row.get("index")) == ff_index:
                    return ff_index, selected_lang
            except Exception:
                continue
    if src_id is not None:
        candidate = int(src_id) - 1
        for row in streams:
            if not isinstance(row, dict):
                continue
            try:
                if int(row.get("index")) == candidate:
                    return candidate, selected_lang
            except Exception:
                continue

    best_idx: int | None = None
    best_score = 0
    for row in streams:
        if not isinstance(row, dict):
            continue
        try:
            idx = int(row.get("index"))
        except Exception:
            continue
        score = 0
        row_lang = _normalize_lang_pref(str(row.get("language") or ""))
        if selected_lang and _language_matches(selected_lang, row_lang):
            score += 3
        row_display = str(row.get("display") or "").strip().lower()
        if selected_title and row_display:
            if selected_title in row_display or row_display in selected_title:
                score += 2
            elif selected_title_tokens:
                token_hits = sum(1 for tok in selected_title_tokens if tok in row_display)
                score += min(2, token_hits)
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx, selected_lang


def runtime_selected_audio_stream(audio_streams: list[dict[str, object]]) -> tuple[int | None, str]:
    """Resolve selected Jellyfin audio stream index from mpv runtime track data."""
    try:
        track_list = player.mpv_get("track-list")
    except Exception:
        track_list = None
    return _match_runtime_selected_stream(audio_streams, track_list, kind="audio")


def runtime_selected_subtitle_stream(
    subtitle_streams: list[dict[str, object]],
) -> tuple[int | None, str, bool]:
    """Resolve selected Jellyfin subtitle stream index from mpv runtime track data."""
    try:
        props = player.mpv_get_many(["track-list", "sid", "sub-visibility"])
    except Exception:
        props = {}
    track_list = props.get("track-list") if isinstance(props, dict) else None
    sid_raw = props.get("sid") if isinstance(props, dict) else None
    sub_visible = props.get("sub-visibility") if isinstance(props, dict) else None
    if subtitle_state(sid_raw, sub_visible) == "off":
        return None, "off", True
    idx, selected_lang = _match_runtime_selected_stream(
        subtitle_streams, track_list, kind="subtitle"
    )
    return idx, selected_lang, False


def _provided_progress_snapshot() -> dict | None:
    payload = progress_snapshot()
    if not isinstance(payload, dict) or not payload:
        return None
    current_intent = _current_playback_intent_safe()
    with _OUTBOUND_REPORT_STATE_LOCK:
        hint_seq = getattr(_ACTIVE_PROGRESS_HINT_SEQ, "seq", None)
        if hint_seq is not None and not _outbound_progress_seq_active_locked(hint_seq):
            return None
        if _is_stopped_outbound_target_locked(
            payload.get("ItemId"),
            payload.get("PlaySessionId"),
            current_intent=current_intent,
        ):
            return None
    return payload


def emit_progress_hint() -> None:
    """Trigger an immediate best-effort progress push without blocking request paths."""
    global _OUTBOUND_REPORT_SEQ
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    is_custom = _is_custom_jellyfin_item(now)
    current_intent = _current_playback_intent_safe()
    with _OUTBOUND_REPORT_STATE_LOCK:
        if isinstance(now, dict) and _is_stopped_outbound_target_locked(
            now.get("jellyfin_item_id"),
            _first_nonempty_str(
                [
                    now.get("jellyfin_play_session_id"),
                    _extract_play_session_id_from_url(str(now.get("url") or "")),
                ]
            ),
            current_intent=current_intent,
        ):
            return
        _OUTBOUND_REPORT_SEQ += 1
        seq = _OUTBOUND_REPORT_SEQ
        ticket = _claim_outbound_ticket()

    now_snapshot = dict(now) if isinstance(now, dict) else None

    def _run() -> None:
        with _outbound_report_turn(ticket):
            with _OUTBOUND_REPORT_STATE_LOCK:
                if not _outbound_progress_seq_active_locked(seq):
                    return
            _ACTIVE_PROGRESS_HINT_SEQ.seq = seq
            try:
                if is_custom and isinstance(now_snapshot, dict):
                    from . import browse_service

                    custom_payload = _build_progress_payload_for_now(now_snapshot)
                    browse_service.report_custom_jellyfin_playback_event(
                        now_snapshot, "progress", custom_payload
                    )
                else:
                    jellyfin_receiver.send_progress_once()
            except Exception:
                pass
            finally:
                _ACTIVE_PROGRESS_HINT_SEQ.seq = None

    try:
        threading.Thread(target=_run, daemon=True, name="relaytv-jellyfin-progress-hint").start()
    except Exception:
        _abandon_outbound_ticket(ticket)


def emit_playback_start_hint() -> None:
    """Announce playback start, then the first progress tick, off the request path.

    Ordering matters: Jellyfin builds the session's now-playing item from the
    start report, so a progress post that beats it describes an item the server
    does not think is playing yet.
    """
    global _OUTBOUND_REPORT_SEQ, _OUTBOUND_STOPPED_INTENT, _OUTBOUND_STOPPED_TARGET
    with _OUTBOUND_REPORT_STATE_LOCK:
        _OUTBOUND_REPORT_SEQ += 1
        seq = _OUTBOUND_REPORT_SEQ
        _OUTBOUND_STOPPED_INTENT = None
        _OUTBOUND_STOPPED_TARGET = None
        ticket = _claim_outbound_ticket()

    def _run() -> None:
        with _outbound_report_turn(ticket):
            with _OUTBOUND_REPORT_STATE_LOCK:
                if _OUTBOUND_STOPPED_SEQ >= seq:
                    return
            now_snapshot = dict(state.NOW_PLAYING) if isinstance(state.NOW_PLAYING, dict) else None
            if _is_custom_jellyfin_item(now_snapshot):
                try:
                    custom_payload = _build_progress_payload_for_now(now_snapshot)
                except Exception:
                    custom_payload = None
                with _OUTBOUND_REPORT_STATE_LOCK:
                    if _OUTBOUND_STOPPED_SEQ >= seq:
                        return
                if isinstance(now_snapshot, dict) and isinstance(custom_payload, dict) and custom_payload:
                    try:
                        from . import browse_service

                        browse_service.report_custom_jellyfin_playback_event(
                            now_snapshot, "start", custom_payload
                        )
                    except Exception:
                        pass
                with _OUTBOUND_REPORT_STATE_LOCK:
                    if not _outbound_progress_seq_active_locked(seq):
                        return
                _ACTIVE_PROGRESS_HINT_SEQ.seq = seq
                try:
                    if isinstance(now_snapshot, dict):
                        from . import browse_service

                        tick_payload = _build_progress_payload_for_now(now_snapshot)
                        browse_service.report_custom_jellyfin_playback_event(
                            now_snapshot, "progress", tick_payload
                        )
                except Exception:
                    pass
                finally:
                    _ACTIVE_PROGRESS_HINT_SEQ.seq = None
                return
            try:
                payload = progress_snapshot()
            except Exception:
                payload = None
            with _OUTBOUND_REPORT_STATE_LOCK:
                if _OUTBOUND_STOPPED_SEQ >= seq:
                    return
            if isinstance(payload, dict) and payload:
                try:
                    jellyfin_receiver.send_playback_start_once(payload)
                except Exception:
                    pass
                try:
                    sync_user_watch_start(now_snapshot, payload)
                except Exception:
                    pass
            with _OUTBOUND_REPORT_STATE_LOCK:
                if not _outbound_progress_seq_active_locked(seq):
                    return
            _ACTIVE_PROGRESS_HINT_SEQ.seq = seq
            try:
                jellyfin_receiver.send_progress_once()
            except Exception:
                pass
            finally:
                _ACTIVE_PROGRESS_HINT_SEQ.seq = None

    try:
        threading.Thread(target=_run, daemon=True, name="relaytv-jellyfin-start-hint").start()
    except Exception:
        _abandon_outbound_ticket(ticket)


def server_selects_tracks(now: dict) -> bool:
    """A converted output's demux indexes are unrelated to its source catalog."""
    return (
        str(now.get("jellyfin_stream_mode") or "").lower() in {"transcode", "remux"}
        or "burn" in str(now.get("jellyfin_stream_reason") or "").lower()
        or bool(now.get("jellyfin_subtitle_burned_in"))
    )


def _custom_track_server(now: dict) -> dict | None:
    if not _is_custom_jellyfin_item(now):
        return None
    from . import browse_service

    sentinel = media_identity.parse_jellyfin_sentinel_url(now.get("url")) or {}
    sid = str(now.get("browse_server_id") or sentinel.get("server_id") or "").strip()
    server = browse_service._find_server_by_id(sid)
    origin = url_origin(str(now.get("url") or "")) if not sentinel else ""
    if (
        not server or server.get("type") not in {"emby", "jellyfin"}
        or server.get("enabled") is False
        or (origin and not _same_origin(origin, str(server.get("server_url") or "")))
    ):
        raise HTTPException(409, "Jellyfin playback server is unavailable")
    return server


def _stored_index(now: dict, field: str) -> str:
    value = now.get(field)
    return "" if value is None else str(value).strip()


def _track_user(now: dict) -> str:
    return _first_nonempty_str([
        now.get("jellyfin_controlling_user_id"), now.get("_jellyfin_metadata_user_id"),
    ])


def track_detail(now: dict, *, refresh: bool = False, server_url: str | None = None) -> dict:
    """Look up only the originating server, user and media version."""
    sentinel = media_identity.parse_jellyfin_sentinel_url(now.get("url")) or {}
    url = str(now.get("url") or "")
    item_id = str(now.get("jellyfin_item_id") or sentinel.get("item_id") or extract_item_id_from_url_raw(url))
    mid = str(now.get("jellyfin_media_source_id") or sentinel.get("media_source_id")
              or extract_media_source_id_from_url(url))
    if not item_id:
        raise HTTPException(409, "missing jellyfin item_id for current playback")
    server = _custom_track_server(now)
    if server:
        from . import browse_service

        sid = str(now.get("browse_server_id") or sentinel.get("server_id"))
        encoded = browse_service.encode_item_id(sid, item_id)
        if browse_service.decode_item_id(encoded) != (sid, item_id):
            raise HTTPException(409, "unexpected Jellyfin item origin")
        detail = _project_detail_media_source(
            browse_service.get_unified_item_detail(encoded, refresh=refresh), mid,
        )
    else:
        if not _belongs_to_primary_jellyfin(now, configured_server_url=server_url):
            raise HTTPException(409, "now_playing is not a primary jellyfin item")
        detail = _get_item_detail_for_source(
            item_id, media_source_id=mid, user_id_override=_track_user(now), refresh=refresh,
        )
    if not detail or (mid and detail.get("media_source_id") and detail["media_source_id"] != mid):
        raise HTTPException(502, "Jellyfin media source is unavailable")
    return detail


def _require_current_jellyfin_item(
    *, server_status: dict | None = None
) -> tuple[dict, str]:
    """Return (now_playing, item_id) for the active Jellyfin item or raise 409/502."""
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if not isinstance(now, dict) or not now:
        raise HTTPException(status_code=409, detail="no active now_playing item")
    provider = str(now.get("provider") or "").strip().lower()
    item_id = str(now.get("jellyfin_item_id") or "").strip()
    if not item_id:
        sentinel = media_identity.parse_jellyfin_sentinel_url(now.get("url")) or {}
        item_id = sentinel.get("item_id") or extract_item_id_from_url_raw(str(now.get("url") or ""))
    if provider != "jellyfin" and not item_id:
        raise HTTPException(status_code=409, detail="now_playing is not a jellyfin item")
    status_url = (
        str(server_status.get("server_url") or "").strip()
        if isinstance(server_status, dict) and "server_url" in server_status
        else None
    )
    if not _is_custom_jellyfin_item(now) and not _belongs_to_primary_jellyfin(
        now, configured_server_url=status_url
    ):
        raise HTTPException(status_code=409, detail="now_playing is not a primary jellyfin item")
    if not item_id:
        raise HTTPException(status_code=409, detail="missing jellyfin item_id for current playback")
    return now, item_id


def _capture_switch_position(now: dict) -> tuple[float | None, bool, str | None]:
    """Return (start_pos, was_paused, pause_reason) for an in-place restart."""
    was_playing = bool(player.is_playing())
    try:
        props = {}
        if was_playing:
            getter = player.mpv_get_many
            options = {"fresh": True} if player._accepts_kwarg(getter, "fresh") else {}
            props = getter(["time-pos", "pause"], **options)
    except Exception:
        props = {}
    start_pos: float | None = None
    if isinstance(props, dict):
        try:
            raw_pos = props.get("time-pos")
            if raw_pos is not None:
                start_pos = float(raw_pos)
        except Exception:
            start_pos = None
    if start_pos is None:
        try:
            raw_resume = now.get("resume_pos")
            if raw_resume is not None:
                start_pos = float(raw_resume)
        except Exception:
            start_pos = None
    was_paused = (
        bool((props or {}).get("pause"))
        or str(getattr(state, "SESSION_STATE", "") or "").strip().lower() == "paused"
    )
    pause_reason = state.get_pause_reason() if hasattr(state, "get_pause_reason") else None
    return start_pos, was_paused, pause_reason


def _restart_with_stream_params(
    *,
    now: dict,
    detail: dict,
    item_id: str,
    server_url: str,
    media_source_id: str,
    audio_stream_index: str,
    subtitle_stream_index: str,
    start_pos: float | None,
    mode: str,
    expected_generation: str | None = None,
    retry_direct: Callable[[], bool] | None = None,
    control_revisions: tuple[int, int] | None = None,
) -> dict:
    """Restart current playback with rewritten stream params; returns now_playing."""
    try:
        settings_snapshot = state.get_settings()
    except Exception:
        settings_snapshot = {}
    settings_dict = settings_snapshot if isinstance(settings_snapshot, dict) else {}
    effective_mode = effective_playback_mode(settings_dict)
    custom = _custom_track_server(now)
    params = dict(
        media_source_id=media_source_id,
        audio_stream_index=audio_stream_index,
        subtitle_stream_index=subtitle_stream_index,
    )
    if custom:
        from . import browse_service

        selected_stream = browse_service._resolve_custom_jf_playback_url(
            custom, item_id, detail=detail, settings=settings_dict, **params,
        )
        source_url = str(selected_stream.get("url") or "")
        playback_service.require_generation(expected_generation)
        if not _same_origin(source_url, str(custom.get("server_url") or "")):
            raise HTTPException(502, "invalid custom Jellyfin playback origin")
    else:
        effective_server_url = server_url or _active_configured_server_url()
        if not _belongs_to_primary_jellyfin(now, configured_server_url=effective_server_url):
            raise HTTPException(409, "unexpected Jellyfin playback origin")
        auth_token = catalog_token() if effective_server_url else ""
        effective_server_url = effective_server_url or url_origin(str(now.get("url") or ""))
        auth_token = auth_token or _extract_api_key_from_url(str(now.get("url") or ""))
        source_url = build_item_stream_url(
            item_id, server_url=effective_server_url, api_key=auth_token, **params,
        )

        def negotiate(settings: dict) -> dict:
            return select_playback_url(
                item_id=item_id, source_url=source_url, server_url=effective_server_url,
                api_key=auth_token, settings=settings, item_detail=detail,
                user_id_override=_track_user(now), **params,
            )

        selected_stream = negotiate(settings_dict)
        if (
            selected_stream.get("mode") == "direct"
            # Only retry a static stream when in-player selection already failed
            # on the original direct file. A converted stream has no such evidence.
            and not server_selects_tracks(now)
            and effective_mode in {"auto", "transcode"}
            and effective_server_url
            and "static=true" in str(selected_stream.get("url") or source_url).lower()
        ):
            playback_service.require_generation(expected_generation)
            renegotiated = negotiate({**settings_dict, "jellyfin_playback_mode": "transcode"})
            if renegotiated.get("url"):
                selected_stream = dict(renegotiated)
                if selected_stream.get("reason") == "forced_transcode_mode" and effective_mode == "auto":
                    selected_stream["reason"] = "track_switch_transcode"
        source_url = normalize_source_url(
            str(selected_stream.get("url") or source_url),
            server_url=effective_server_url, api_key=auth_token,
        )
    playback_service.require_generation(expected_generation)
    selected_mid = selected_stream.get("media_source_id") or extract_media_source_id_from_url(source_url)
    if media_source_id and selected_mid and media_source_id != selected_mid:
        raise HTTPException(502, "unexpected Jellyfin media source")
    media_source_id = media_source_id or selected_mid
    source_url = apply_stream_params(
        source_url, audio_stream_index=audio_stream_index, subtitle_stream_index=subtitle_stream_index,
    )
    if not source_url:
        raise HTTPException(status_code=502, detail="unable to build jellyfin stream url")

    play_session_id = _first_nonempty_str(
        [
            selected_stream.get("play_session_id"),
            _extract_play_session_id_from_url(source_url),
        ]
    )
    reason = str(selected_stream.get("reason") or "")
    burned_in = bool(
        subtitle_stream_index and subtitle_stream_index != "-1" and (
            selected_stream.get("jellyfin_subtitle_burned_in")
            or selected_stream.get("subtitle_burned_in")
            or "burn" in reason.lower()
            or (
                selected_stream.get("mode") == "transcode"
                and (
                    _subtitle_requires_transcode(detail, subtitle_stream_index)[1] == "image_subtitle_burn_in"
                    or (
                        now.get("jellyfin_subtitle_burned_in")
                        and _stored_index(now, "jellyfin_subtitle_stream_index") == subtitle_stream_index
                    )
                )
            )
        )
    )
    play_payload = {
        "url": source_url,
        "jellyfin_subtitle_burned_in": burned_in,
        "provider": now.get("provider") or "jellyfin",
        **({"browse_server_id": custom["id"], "browse_server_type": custom["type"]} if custom else {}),
        "jellyfin_stream_mode": selected_stream.get("mode") or "direct",
        "jellyfin_stream_reason": reason,
        **{k: now[k] for k in ("duration_sec", "browse_server_id", "browse_server_type") if k in now},
        **{k: detail[k] for k in ("audio_streams", "subtitle_streams") if k in detail},
        "title": str(now.get("title") or "").strip() or f"Jellyfin item {item_id}",
        **({"channel": now.get("channel")} if now.get("channel") else {}),
        **({"thumbnail": now.get("thumbnail")} if now.get("thumbnail") else {}),
        **({"thumbnail_local": now.get("thumbnail_local")} if now.get("thumbnail_local") else {}),
        "jellyfin_item_id": item_id,
        **({"jellyfin_media_source_id": media_source_id} if media_source_id else {}),
        **({"jellyfin_play_session_id": play_session_id} if play_session_id else {}),
        **(
            {"jellyfin_controlling_user_id": now.get("jellyfin_controlling_user_id")}
            if now.get("jellyfin_controlling_user_id")
            else {}
        ),
        **(
            {"_jellyfin_metadata_user_id": now.get("_jellyfin_metadata_user_id")}
            if now.get("_jellyfin_metadata_user_id")
            else {}
        ),
        **(
            {"jellyfin_audio_stream_index": audio_stream_index}
            if audio_stream_index is not None
            else {}
        ),
        **(
            {"jellyfin_subtitle_stream_index": subtitle_stream_index}
            if subtitle_stream_index is not None
            else {}
        ),
    }

    # Claim only after negotiation. A Stop or another Play during lookup wins.
    was_paused, pause_reason = False, None
    if control_revisions is None:
        intent = playback_service.claim_control_intent(expected_generation)
    else:
        # A fresh property read may still lag a just-acknowledged seek or
        # resume. Serialize the final sample and claim with those commands.
        with playback_service.track_restart_controls():
            playback_service.require_generation(expected_generation)
            current = state.NOW_PLAYING or now
            start_pos, was_paused, pause_reason = _capture_switch_position(current)
            pause_rev, seek_rev = control_revisions
            if pause_rev != state.SESSION_PAUSE_REVISION:
                was_paused = state.SESSION_STATE == "paused"
                pause_reason = state.get_pause_reason()
            if seek_rev != player._SEEK_COMMAND_REVISION:
                seek = player.active_playback_seek_baseline(current)
                if seek is not None:
                    start_pos = seek[0]
            intent = playback_service.claim_control_intent(expected_generation)
    playback_service.suppress_auto_next(2.0)
    try:
        switched = playback_service.play_now(
            play_payload, use_resolver=False, cec=None, clear_queue=False,
            mode=mode, start_pos=start_pos, pause=was_paused,
            playback_intent=intent, raise_on_superseded=True,
        )
    except player.PlaybackSupersededError:
        raise HTTPException(409, "superseded") from None
    now_out = {**play_payload, **(switched or {})}

    if not player.playback_intent_current(intent):
        raise HTTPException(409, "superseded")
    generation = playback_service.playback_generation()
    pause_revision = state.SESSION_PAUSE_REVISION
    if retry_direct and not server_selects_tracks(now_out):
        with player.control_dispatch(generation):
            confirmed = retry_direct()
        playback_service.require_generation(generation)
        if not confirmed:
            raise HTTPException(502, "Track selection was not confirmed")
    now_out = enrich_now_stream_metadata(
        now_out, detail=detail, audio_stream_index=audio_stream_index,
        subtitle_stream_index=subtitle_stream_index,
    )
    playback_service.require_generation(generation)
    if retry_direct:
        playback_service.commit_track_switch(
            intent, now_out, was_paused=was_paused, pause_reason=pause_reason,
            pause_revision=pause_revision,
        )
    return now_out


def stream_options_for_item(
    *,
    kind: Literal["audio", "subtitle"],
    refresh: bool = False,
    now: Any = _UNSET,
    extract_item_id_fn: Callable[[str | None], str] | None = None,
    extract_stream_index_fn: Callable[[str], str] | None = None,
    runtime_selected_fn: Callable[[list[dict[str, object]]], tuple] | None = None,
) -> dict[str, object]:
    """Assemble current audio or subtitle stream options for the active Jellyfin item."""
    if kind not in ("audio", "subtitle"):
        raise ValueError(f"unsupported stream kind: {kind}")
    is_subtitle = kind == "subtitle"
    now_obj = (
        (state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None)
        if now is _UNSET
        else now
    )
    if not isinstance(now_obj, dict) or not now_obj:
        raise HTTPException(status_code=409, detail="no active now_playing item")
    provider = str(now_obj.get("provider") or "").strip().lower()
    item_id = str(now_obj.get("jellyfin_item_id") or "").strip()
    extract_iid = extract_item_id_fn or extract_item_id_from_url_raw
    if not item_id:
        item_id = extract_iid(str(now_obj.get("url") or ""))
    if provider != "jellyfin" and not item_id:
        raise HTTPException(status_code=409, detail="now_playing is not a jellyfin item")
    if not item_id:
        raise HTTPException(status_code=409, detail="missing jellyfin item_id for current playback")
    try:
        detail = track_detail({**now_obj, "jellyfin_item_id": item_id}, refresh=refresh)
    except HTTPException:
        raise
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(
            status_code=502,
            detail=(
                "failed to fetch jellyfin subtitle options"
                if is_subtitle
                else "failed to fetch jellyfin stream options"
            ),
        )

    streams_key = "subtitle_streams" if is_subtitle else "audio_streams"
    streams = (
        detail.get(streams_key)
        if isinstance(detail, dict) and isinstance(detail.get(streams_key), list)
        else []
    )
    index_field = "jellyfin_subtitle_stream_index" if is_subtitle else "jellyfin_audio_stream_index"
    extract_idx = extract_stream_index_fn or (
        extract_subtitle_stream_index_from_url if is_subtitle else extract_audio_stream_index_from_url
    )
    current_idx = _first_nonempty_str(
        [
            _stored_index(now_obj, index_field),
            extract_idx(str(now_obj.get("url") or "")),
        ]
    )
    converted = server_selects_tracks(now_obj)
    if converted:
        runtime_lang = ""
        current_is_off = is_subtitle and current_idx == "-1"
    elif is_subtitle:
        runtime_fn = runtime_selected_fn or runtime_selected_subtitle_stream
        runtime_idx, runtime_lang, runtime_off = runtime_fn(streams)
        if runtime_off:
            current_idx = "-1"
        elif runtime_idx is not None:
            current_idx = str(runtime_idx)
        current_is_off = current_idx == "-1"
    else:
        runtime_fn = runtime_selected_fn or runtime_selected_audio_stream
        runtime_idx, runtime_lang = runtime_fn(streams)
        if runtime_idx is not None:
            current_idx = str(runtime_idx)
        current_is_off = False

    selected_numeric: int | None = None
    try:
        if not current_is_off and current_idx != "":
            selected_numeric = int(current_idx)
    except Exception:
        selected_numeric = None

    options: list[dict[str, object]] = (
        [
            {
                "index": -1,
                "language": "",
                "display": "Off",
                "is_default": False,
                "is_current": current_is_off,
                "is_off": True,
            }
        ]
        if is_subtitle
        else []
    )
    current_opt: dict[str, object] | None = (
        options[0] if (is_subtitle and current_is_off) else None
    )
    fallback_default: dict[str, object] | None = None
    fallback_first: dict[str, object] | None = None
    for row in streams:
        if not isinstance(row, dict):
            continue
        try:
            idx_int = int(row.get("index"))
        except Exception:
            continue
        opt: dict[str, object] = {
            "index": idx_int,
            "language": str(row.get("language") or "").strip(),
            "display": str(row.get("display") or "").strip(),
            "is_default": bool(row.get("is_default")),
            "is_current": False,
        }
        if is_subtitle:
            opt["is_off"] = False
        if fallback_first is None:
            fallback_first = opt
        if bool(opt["is_default"]) and fallback_default is None:
            fallback_default = opt
        if selected_numeric is not None and idx_int == selected_numeric:
            opt["is_current"] = True
            current_opt = opt
        options.append(opt)

    if not converted and current_opt is None and fallback_default is not None:
        for opt in options:
            if int(opt.get("index")) == int(fallback_default.get("index")):
                opt["is_current"] = True
                current_opt = opt
                break
    if not converted and current_opt is None and fallback_first is not None:
        for opt in options:
            if int(opt.get("index")) == int(fallback_first.get("index")):
                opt["is_current"] = True
                current_opt = opt
                break

    lang_key = "subtitle_language" if is_subtitle else "audio_language"
    prefixed_lang_key = f"jellyfin_{lang_key}"
    current_lang = (
        "off"
        if current_is_off
        else _first_nonempty_str(
            [
                str((current_opt or {}).get("language") or "").strip(),
                runtime_lang,
                str(now_obj.get(prefixed_lang_key) or "").strip(),
                str(now_obj.get(lang_key) or "").strip(),
                str(detail.get(lang_key) if isinstance(detail, dict) else "").strip(),
            ]
        )
    )
    if is_subtitle:
        return {
            "ok": True,
            "item_id": item_id,
            "current_subtitle_stream_index": (
                -1 if current_is_off else (current_opt or {}).get("index")
            ),
            "current_subtitle_language": current_lang,
            "current_subtitle_off": current_is_off,
            "options": options,
        }
    return {
        "ok": True,
        "item_id": item_id,
        "current_audio_stream_index": (current_opt or {}).get("index"),
        "current_audio_language": current_lang,
        "options": options,
    }


def _switch_stream_track(
    requested_index: object,
    *,
    kind: Literal["audio", "subtitle"],
    server_status: dict,
    persist_preference: bool = True,
    expected_generation: str | None = None,
) -> dict:
    if expected_generation is None:
        expected_generation = playback_service.playback_generation()
    playback_service.require_generation(expected_generation)
    intent = player.current_playback_intent()
    is_subtitle = kind == "subtitle"
    now, item_id = _require_current_jellyfin_item(server_status=server_status)
    control_revisions = state.SESSION_PAUSE_REVISION, player._SEEK_COMMAND_REVISION
    try:
        detail = track_detail(now, server_url=server_status.get("server_url"))
    except HTTPException:
        playback_service.require_generation(expected_generation)
        raise
    except Exception as e:
        playback_service.require_generation(expected_generation)
        if not _is_custom_jellyfin_item(now):
            jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin item detail")

    playback_service.require_generation(expected_generation)
    streams_key = "subtitle_streams" if is_subtitle else "audio_streams"
    streams = (
        detail.get(streams_key)
        if isinstance(detail, dict) and isinstance(detail.get(streams_key), list)
        else []
    )
    try:
        if type(requested_index) not in (int, str):
            raise ValueError
        requested_idx = int(requested_index)
    except Exception:
        raise HTTPException(
            status_code=400,
            detail=("subtitle index must be an integer" if is_subtitle else "audio index must be an integer"),
        )
    if is_subtitle:
        if requested_idx < -1:
            raise HTTPException(
                status_code=400, detail="subtitle index must be -1 or non-negative"
            )
    elif requested_idx < 0:
        raise HTTPException(status_code=400, detail="audio index must be non-negative")

    requested_language = ""
    requested_display = ""
    if not is_subtitle or requested_idx >= 0:
        valid = False
        for row in streams:
            if not isinstance(row, dict):
                continue
            try:
                if track_id(row.get("index"), catalog=True) == requested_idx:
                    valid = True
                    requested_language = str(row.get("language") or "").strip()
                    requested_display = str(row.get("display") or "").strip()
                    break
            except Exception:
                continue
        if not valid:
            raise HTTPException(
                status_code=400,
                detail=(
                    "requested subtitle stream index is unavailable"
                    if is_subtitle
                    else "requested audio stream index is unavailable"
                ),
            )

    preferred_lang = (
        "off"
        if (is_subtitle and requested_idx < 0)
        else _normalize_lang_pref(requested_language)
    )

    def save_preference() -> int:
        if not persist_preference or not (is_subtitle or preferred_lang):
            return 0
        setting_key = "jellyfin_sub_lang" if is_subtitle else "jellyfin_audio_lang"
        try:
            state.update_settings({setting_key: preferred_lang})
        except Exception:
            pass
        try:
            if is_subtitle:
                runtime_config.set_value("RELAYTV_JELLYFIN_SUB_LANG", preferred_lang)
            else:
                runtime_config.set_value("RELAYTV_JELLYFIN_AUDIO_LANG", preferred_lang)
        except Exception:
            pass
        try:
            return int(retarget_queue_stream_preferences())
        except Exception:
            return 0

    media_source_id = _first_nonempty_str(
        [
            str(now.get("jellyfin_media_source_id") or "").strip(),
            extract_media_source_id_from_url(str(now.get("url") or "")),
            str(detail.get("media_source_id") or "").strip(),
        ]
    )
    if is_subtitle:
        audio_stream_index = _first_nonempty_str(
            [
                _stored_index(now, "jellyfin_audio_stream_index"),
                extract_audio_stream_index_from_url(str(now.get("url") or "")),
            ]
        )
        subtitle_stream_index = "-1" if requested_idx < 0 else str(requested_idx)
    else:
        subtitle_stream_index = _first_nonempty_str(
            [
                _stored_index(now, "jellyfin_subtitle_stream_index"),
                extract_subtitle_stream_index_from_url(str(now.get("url") or "")),
            ]
        )
        audio_stream_index = str(requested_idx)

    def _try_mpv(sampled_tracks: object = _UNSET) -> bool:
        setter = try_set_mpv_subtitle_track if is_subtitle else try_set_mpv_audio_track
        kwargs = {"language": requested_language, "display": requested_display}
        if is_subtitle:
            kwargs["off"] = requested_idx < 0
        if player._accepts_kwarg(setter, "preferred_stream_index"):
            kwargs["preferred_stream_index"] = requested_idx if requested_idx >= 0 else None
        if player._accepts_kwarg(setter, "sampled_tracks"):
            kwargs["sampled_tracks"] = sampled_tracks
        return bool(setter(**kwargs))

    def _result(now_out: dict, *, method: str = "") -> dict:
        queue_retargeted = save_preference()
        emit_progress_hint()
        lang_val = str(
            now_out.get(
                "jellyfin_subtitle_language" if is_subtitle else "jellyfin_audio_language"
            )
            or now_out.get("subtitle_language" if is_subtitle else "audio_language")
            or ""
        ).strip()
        res: dict[str, object] = {
            "ok": True,
            **({"method": method} if method else {}),
            "item_id": item_id,
            **(
                {
                    "current_subtitle_stream_index": requested_idx,
                    "current_subtitle_language": lang_val,
                    "current_subtitle_off": requested_idx < 0,
                }
                if is_subtitle
                else {
                    "current_audio_stream_index": requested_idx,
                    "current_audio_language": lang_val,
                }
            ),
            "queued_items_retargeted": queue_retargeted,
            "now_playing": now_out,
        }
        return res

    playback_service.require_generation(expected_generation)
    if not server_selects_tracks(now):
        # The track read and selection acknowledgement can both outlive the item.
        sampled_tracks = None
        if requested_idx >= 0:
            try:
                sampled_tracks = player.mpv_get("track-list")
            except Exception:
                sampled_tracks = None

        playback_service.require_generation(expected_generation)
        with player.control_dispatch(expected_generation):
            switched = _try_mpv(sampled_tracks)
        playback_service.require_generation(expected_generation)
        if switched:
            updated = enrich_now_stream_metadata(
                dict(state.NOW_PLAYING), detail=detail, sample_runtime=False,
                audio_stream_index=audio_stream_index,
                subtitle_stream_index=subtitle_stream_index,
            )
            playback_service.commit_track_switch(intent, updated)
            return _result(updated, method="mpv_runtime_sid" if is_subtitle else "mpv_runtime_aid")

    now_out = _restart_with_stream_params(
        now=now,
        detail=detail if isinstance(detail, dict) else {},
        item_id=item_id,
        server_url=str(server_status.get("server_url") or ""),
        media_source_id=media_source_id,
        audio_stream_index=audio_stream_index,
        subtitle_stream_index=subtitle_stream_index,
        start_pos=None,
        mode=("jellyfin_subtitle_switch" if is_subtitle else "jellyfin_audio_switch"),
        expected_generation=expected_generation, retry_direct=_try_mpv,
        control_revisions=control_revisions,
    )
    return _result(now_out)


def switch_audio_track(
    requested_index: object, *, server_status: dict, persist_preference: bool = True,
    expected_generation: str | None = None,
) -> dict:
    """Switch the audio track of the current Jellyfin item.

    Prefers an in-place mpv track change; falls back to restarting playback
    with a rewritten stream URL at the captured position. Raises HTTPException
    with the same statuses the route historically returned.
    """
    return _switch_stream_track(
        requested_index, kind="audio", server_status=server_status,
        persist_preference=persist_preference, expected_generation=expected_generation,
    )


def switch_subtitle_track(
    requested_index: object, *, server_status: dict, persist_preference: bool = True,
    expected_generation: str | None = None,
) -> dict:
    """Switch (or turn off) the subtitle track of the current Jellyfin item.

    Same in-place-first strategy and HTTP error statuses as
    ``switch_audio_track``; index -1 turns subtitles off.
    """
    return _switch_stream_track(
        requested_index, kind="subtitle", server_status=server_status,
        persist_preference=persist_preference, expected_generation=expected_generation,
    )


def complete_ratio() -> float:
    try:
        ratio = float(os.getenv("RELAYTV_JELLYFIN_COMPLETE_RATIO", "0.98"))
    except Exception:
        ratio = 0.98
    return min(0.999, max(0.0, ratio))


def complete_remaining_sec() -> float:
    try:
        sec = float(os.getenv("RELAYTV_JELLYFIN_COMPLETE_REMAINING_SEC", "0"))
    except Exception:
        sec = 0.0
    return max(0.0, sec)


def snap_position_ticks(pos_ticks: int, run_ticks: int | None = None) -> int:
    pos = max(0, int(pos_ticks or 0))
    try:
        run = int(run_ticks) if run_ticks is not None else None
    except Exception:
        run = None
    if run is None or run <= 0:
        return pos
    if pos >= run:
        return run
    if pos >= int(run * complete_ratio()):
        return run
    remain_sec = complete_remaining_sec()
    if remain_sec > 0.0:
        remain_ticks = int(remain_sec * 10_000_000)
        if (run - pos) <= max(0, remain_ticks):
            return run
    return pos


def played_percentage(pos_ticks: int, run_ticks: int | None = None) -> float | None:
    try:
        run = int(run_ticks) if run_ticks is not None else None
    except Exception:
        run = None
    if run is None or run <= 0:
        return None
    try:
        pct = (float(max(0, int(pos_ticks or 0))) / float(run)) * 100.0
    except Exception:
        return None
    if pct < 0.0:
        pct = 0.0
    if pct > 100.0:
        pct = 100.0
    return round(pct, 3)


def _build_stopped_payload_for_now(
    now: dict | None,
    position_sec: float | None = None,
    duration_sec: float | None = None,
) -> dict | None:
    if not isinstance(now, dict):
        return None
    item_id = _first_nonempty_str(
        [
            now.get("jellyfin_item_id"),
            extract_item_id_from_url_raw(str(now.get("url") or "")),
        ]
    )
    if not item_id:
        return None
    pos_f = None
    if position_sec is not None:
        try:
            pos_f = float(position_sec)
        except Exception:
            pos_f = None
    if pos_f is None:
        try:
            rp = now.get("resume_pos")
            pos_f = float(rp) if rp is not None else None
        except Exception:
            pos_f = None
    if pos_f is None:
        try:
            pos_f = float(getattr(state, "SESSION_POSITION", 0.0) or 0.0)
        except Exception:
            pos_f = 0.0
    dur_f = None
    if duration_sec is not None:
        try:
            dur_f = float(duration_sec)
        except Exception:
            dur_f = None
    if dur_f is None:
        try:
            d = now.get("duration_sec") if now.get("duration_sec") is not None else now.get("duration")
            dur_f = float(d) if d is not None else None
        except Exception:
            dur_f = None
    payload = {
        "ItemId": item_id,
        "IsPaused": False,
    }
    pos_ticks = max(0, int((pos_f or 0.0) * 10_000_000))
    if dur_f is not None and dur_f >= 0:
        run_ticks = int(dur_f * 10_000_000)
        payload["RunTimeTicks"] = run_ticks
        pos_ticks = snap_position_ticks(pos_ticks, run_ticks)
        played_pct = played_percentage(pos_ticks, run_ticks)
        if played_pct is not None:
            payload["PlayedPercentage"] = played_pct
    payload["PositionTicks"] = pos_ticks
    play_session_id = _first_nonempty_str(
        [
            now.get("jellyfin_play_session_id"),
            _extract_play_session_id_from_url(str(now.get("url") or "")),
        ]
    )
    if play_session_id:
        payload["PlaySessionId"] = play_session_id
    media_source_id = _first_nonempty_str(
        [
            now.get("jellyfin_media_source_id"),
            extract_media_source_id_from_url(str(now.get("url") or "")),
        ]
    )
    if media_source_id:
        payload["MediaSourceId"] = media_source_id
    return payload


def stopped_snapshot_from_now(
    now: dict | None,
    position_sec: float | None = None,
    duration_sec: float | None = None,
) -> dict | None:
    if not isinstance(now, dict):
        return None
    item_id = str(now.get("jellyfin_item_id") or "").strip()
    if not item_id or not _belongs_to_primary_jellyfin(now):
        return None
    return _build_stopped_payload_for_now(now, position_sec, duration_sec)


def stopped_snapshot(
    position_sec: float | None = None, duration_sec: float | None = None
) -> dict | None:
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    return stopped_snapshot_from_now(now, position_sec, duration_sec)


def emit_stopped_payload(
    payload: dict | None,
    *,
    now: dict | None = None,
    playback_intent: int | None = None,
    intent_is_current: bool = False,
) -> None:
    global _OUTBOUND_REPORT_SEQ, _OUTBOUND_STOPPED_SEQ, _OUTBOUND_STOPPED_INTENT, _OUTBOUND_STOPPED_TARGET
    if not isinstance(payload, dict) or not payload:
        return
    now_snapshot = (
        dict(now)
        if isinstance(now, dict)
        else (dict(state.NOW_PLAYING) if isinstance(state.NOW_PLAYING, dict) else None)
    )
    stopped_iid = _first_nonempty_str(
        [
            payload.get("ItemId"),
            (now_snapshot or {}).get("jellyfin_item_id"),
        ]
    )
    stopped_psid = _first_nonempty_str(
        [
            payload.get("PlaySessionId"),
            (now_snapshot or {}).get("jellyfin_play_session_id"),
            _extract_play_session_id_from_url(str((now_snapshot or {}).get("url") or "")),
        ]
    )
    stopped_dev_id = _first_nonempty_str(
        [
            (now_snapshot or {}).get("jellyfin_transcode_device_id"),
            _extract_device_id_from_url(str((now_snapshot or {}).get("url") or "")),
        ]
    )
    stopped_generation = jellyfin_receiver.config_generation()
    # The intent lock is not reentrant: a caller reporting from inside an owned
    # playback effect (player.apply_playback_intent) already holds it and passes
    # intent_is_current=True so we never re-enter _INTENT_LOCK.
    if intent_is_current and playback_intent is not None:
        stopped_intent = playback_intent
        is_historical_stop = False
    else:
        current_intent = _current_playback_intent_safe()
        stopped_intent = current_intent if playback_intent is None else playback_intent
        is_historical_stop = (
            playback_intent is not None
            and current_intent is not None
            and playback_intent < current_intent
        )
    with _OUTBOUND_REPORT_STATE_LOCK:
        if not is_historical_stop:
            _OUTBOUND_REPORT_SEQ += 1
            seq = _OUTBOUND_REPORT_SEQ
            _OUTBOUND_STOPPED_SEQ = seq
            _OUTBOUND_STOPPED_INTENT = stopped_intent
            _OUTBOUND_STOPPED_TARGET = _outbound_target_key(stopped_iid, stopped_psid)
        elif _OUTBOUND_STOPPED_INTENT is None:
            # Record historical stop metadata without advancing _OUTBOUND_STOPPED_SEQ
            # so already-queued replacement start reports are never suppressed.
            _OUTBOUND_STOPPED_INTENT = stopped_intent
            _OUTBOUND_STOPPED_TARGET = _outbound_target_key(stopped_iid, stopped_psid)
        ticket = _claim_outbound_ticket()

    def _run() -> None:
        with _outbound_report_turn(ticket):
            if _is_custom_jellyfin_item(now_snapshot):
                try:
                    from . import browse_service

                    browse_service.report_custom_jellyfin_playback_event(
                        now_snapshot, "stopped", payload
                    )
                except Exception:
                    pass
                return
            try:
                jellyfin_receiver.send_progress_payload_once(payload)
            except Exception:
                pass
            try:
                stop_res = jellyfin_receiver.send_playback_stopped_once(payload)
            except Exception:
                stop_res = None
            if stopped_psid and _claim_encoding_delete_once(
                stopped_generation, stopped_dev_id, stopped_psid
            ):
                try:
                    del_fn = jellyfin_receiver.delete_active_encodings
                    del_kwargs: dict[str, object] = {"device_id": stopped_dev_id}
                    try:
                        sig = inspect.signature(del_fn)
                        if "expected_generation" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in sig.parameters.values()
                        ):
                            del_kwargs["expected_generation"] = stopped_generation
                    except (TypeError, ValueError):
                        pass
                    del_fn(stopped_psid, **del_kwargs)
                except Exception:
                    pass
            if not (isinstance(stop_res, dict) and stop_res.get("suppressed_duplicate_stopped")):
                try:
                    sync_user_watch_stopped(now_snapshot, payload)
                except Exception:
                    pass

    try:
        threading.Thread(target=_run, daemon=True, name="relaytv-jellyfin-stopped-hint").start()
    except Exception:
        _abandon_outbound_ticket(ticket)


def emit_stopped_hint(
    position_sec: float | None = None,
    duration_sec: float | None = None,
    *,
    now: dict | None = None,
    playback_intent: int | None = None,
) -> None:
    """Use the stopping command's snapshot when playback can change before reporting."""
    item = state.NOW_PLAYING if now is None else now
    now_snapshot = dict(item) if isinstance(item, dict) else None
    try:
        player.remember_recent_jellyfin_stop(now_snapshot)
    except Exception:
        pass
    if _is_custom_jellyfin_item(now_snapshot):
        stopped_payload = _build_stopped_payload_for_now(now_snapshot, position_sec, duration_sec)
    else:
        stopped_payload = stopped_snapshot_from_now(now_snapshot, position_sec, duration_sec)
    emit_stopped_payload(
        stopped_payload,
        now=now_snapshot,
        playback_intent=playback_intent,
    )


def play_method(now: dict | None) -> str:
    """Report how the stream is being served, in Jellyfin's PlayMethod terms.

    RelayTV always pulls a server-produced stream URL rather than the original
    file, so a direct stream is ``DirectStream``, never ``DirectPlay``.
    """
    mode = str((now or {}).get("jellyfin_stream_mode") or "").strip().lower()
    return "Transcode" if mode == "transcode" else "DirectStream"


def _build_progress_payload_for_now(now: dict | None) -> dict | None:
    if not isinstance(now, dict) or not now:
        return None
    item_id = _first_nonempty_str(
        [
            now.get("jellyfin_item_id"),
            extract_item_id_from_url_raw(str(now.get("url") or "")),
        ]
    )
    if not item_id:
        return None
    is_playing = bool(player.is_playing())
    if not is_playing:
        # RelayTV keeps the last item in NOW_PLAYING so its own UI can resume
        # it, but the Jellyfin session is over: the stopped report already
        # carried the final position. Posting progress anyway re-creates the
        # session's NowPlayingItem seconds after Stop cleared it, leaving a
        # stale "paused" entry on every remote until something else plays.
        # Pausing does not reach here — a paused mpv still reports playing.
        return None
    props = player.mpv_get_many(["pause", "time-pos", "duration", "mute", "volume"])

    pos = props.get("time-pos") if isinstance(props, dict) else None
    dur = props.get("duration") if isinstance(props, dict) else None
    muted = props.get("mute") if isinstance(props, dict) else None
    volume = props.get("volume") if isinstance(props, dict) else None

    try:
        if pos is not None:
            pos_f = float(pos)
        elif now.get("resume_pos") is not None:
            pos_f = float(now.get("resume_pos"))
        else:
            pos_f = float(state.SESSION_POSITION or 0.0)
    except Exception:
        pos_f = 0.0
    try:
        raw_now_dur = (
            now.get("duration_sec") if now.get("duration_sec") is not None else now.get("duration")
        )
        if dur is not None:
            dur_f = float(dur)
        elif raw_now_dur is not None:
            dur_f = float(raw_now_dur)
        else:
            dur_f = None
    except Exception:
        dur_f = None

    pos_ticks = max(0, int(pos_f * 10_000_000))
    payload = {
        "ItemId": item_id,
        "IsPaused": bool(props.get("pause")) if isinstance(props, dict) else False,
        # Without CanSeek the remote renders a read-only progress bar: the
        # scrubber cannot be dragged and Jellyfin will not send Seek at all.
        "CanSeek": True,
        "PlayMethod": play_method(now),
    }
    play_session_id = _first_nonempty_str(
        [
            now.get("jellyfin_play_session_id"),
            _extract_play_session_id_from_url(str(now.get("url") or "")),
        ]
    )
    if play_session_id:
        payload["PlaySessionId"] = play_session_id
    media_source_id = _first_nonempty_str(
        [
            now.get("jellyfin_media_source_id"),
            extract_media_source_id_from_url(str(now.get("url") or "")),
        ]
    )
    if media_source_id:
        payload["MediaSourceId"] = media_source_id
    if dur_f is not None and dur_f >= 0:
        run_ticks = int(dur_f * 10_000_000)
        payload["RunTimeTicks"] = run_ticks
        pos_ticks = snap_position_ticks(pos_ticks, run_ticks)
        played_pct = played_percentage(pos_ticks, run_ticks)
        if played_pct is not None:
            payload["PlayedPercentage"] = played_pct
    payload["PositionTicks"] = pos_ticks
    if muted is not None:
        payload["IsMuted"] = bool(muted)
    if volume is not None:
        try:
            payload["VolumeLevel"] = int(float(volume))
        except Exception:
            pass
    return payload


def progress_snapshot() -> dict | None:
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if not now:
        return None
    item_id = str(now.get("jellyfin_item_id") or "").strip()
    if not item_id or not _belongs_to_primary_jellyfin(now):
        return None
    return _build_progress_payload_for_now(now)


# Command ingress dedupe state (play debounce, command-id dedupe, UI action
# dedupe). Reset on connect/disconnect via reset_command_state().
_JELLYFIN_PLAY_DEBOUNCE_LOCK = threading.Lock()
_JELLYFIN_LAST_PLAY: dict[str, object] = {"ts": 0.0, "url": "", "item_id": "", "start_pos": None}
_JELLYFIN_COMMAND_DEDUPE_LOCK = threading.Lock()
_JELLYFIN_RECENT_COMMAND_IDS: dict[str, float] = {}
_JELLYFIN_UI_ACTION_DEDUPE_LOCK = threading.Lock()
_JELLYFIN_LAST_UI_ACTION: dict[str, object] = {
    "ts": 0.0,
    "command": "",
    "item_id": "",
    "resume_pos": None,
}


def _extract_api_key_from_url(url: str) -> str:
    try:
        q = dict(parse_qsl(urlsplit(str(url or "").strip()).query, keep_blank_values=True))
        return str(q.get("api_key") or q.get("ApiKey") or "").strip()
    except Exception:
        return ""


def smart_item_from_url(
    url: str,
    *,
    start_pos: float | None = None,
    lightweight: bool = False,
    user_id_override: str = "",
    preselected_stream: dict[str, object] | None = None,
    item_detail: dict[str, object] | None = None,
) -> dict:
    """
    Build a playback item for smart/jellyfin paths.
    If the URL looks like Jellyfin media, enrich title/thumbnail/resume from Jellyfin APIs.
    """
    shared = str(url or "").strip()
    candidate = resolver.normalize_shared_url(resolver.extract_first_url(shared))
    item_id = (
        ""
        if _is_non_http_scheme_url(shared) or _is_non_http_scheme_url(candidate)
        else jellyfin_receiver.extract_item_id_from_url(shared)
    )
    st = jellyfin_receiver.status()
    if item_id and (st.get("server_url") or looks_like_media_url(shared)):
        origin = url_origin(shared)
        configured_server = str(st.get("server_url") or "").strip()
        configured_origin = url_origin(configured_server)
        same_configured_origin = not origin or (
            bool(configured_origin) and _same_origin(origin, configured_origin)
        )
        server_url = origin or configured_server
        link_api_key = _extract_api_key_from_url(shared)
        token = link_api_key or (catalog_token() if same_configured_origin else "")
        effective_user_id = user_id_override if same_configured_origin else ""
        explicit_audio_idx = extract_audio_stream_index_from_url(shared)
        explicit_sub_idx = extract_subtitle_stream_index_from_url(shared)
        shared_media_source_id = extract_media_source_id_from_url(shared)
        pref_audio_idx, pref_sub_idx = (
            _preferred_indices_for_item(
                item_id,
                user_id_override=effective_user_id,
                media_source_id=shared_media_source_id,
            )
            if same_configured_origin
            and not (isinstance(preselected_stream, dict) and preselected_stream.get("url"))
            else ("", "")
        )
        effective_audio_idx = (
            explicit_audio_idx if explicit_audio_idx != "" else pref_audio_idx
        )
        effective_sub_idx = explicit_sub_idx if explicit_sub_idx != "" else pref_sub_idx
        normalized_url = normalize_source_url(shared, server_url=server_url, api_key=token)
        normalized_url = apply_stream_params(
            normalized_url,
            audio_stream_index=effective_audio_idx,
            subtitle_stream_index=effective_sub_idx,
        )
        # Share links commonly use /Items/<id>/Download - convert to stream endpoint for consistency.
        low_path = (urlsplit(shared).path or "").lower()
        if "/items/" in low_path and "/download" in low_path:
            normalized_url = build_item_stream_url(
                item_id,
                server_url=server_url,
                api_key=token,
                media_source_id=shared_media_source_id,
                audio_stream_index=effective_audio_idx,
                subtitle_stream_index=effective_sub_idx,
            )
        media_source_id = extract_media_source_id_from_url(normalized_url) or shared_media_source_id
        try:
            settings_snapshot = state.get_settings()
        except Exception:
            settings_snapshot = {}
        if isinstance(preselected_stream, dict) and preselected_stream.get("url"):
            selected = dict(preselected_stream)
        elif same_configured_origin:
            selected = select_playback_url(
                item_id=item_id,
                source_url=normalized_url,
                server_url=server_url,
                api_key=token,
                media_source_id=media_source_id,
                audio_stream_index=effective_audio_idx,
                subtitle_stream_index=effective_sub_idx,
                settings=settings_snapshot,
                user_id_override=effective_user_id,
            )
        else:
            selected = {
                "url": normalized_url,
                "mode": "direct",
                "reason": "foreign_origin",
                "media_source_id": media_source_id,
            }
        normalized_url = normalize_source_url(
            str(selected.get("url") or normalized_url),
            server_url=server_url,
            api_key=token,
        )
        media_source_id = _first_nonempty_str(
            [
                str(selected.get("media_source_id") or "").strip(),
                extract_media_source_id_from_url(normalized_url),
                media_source_id,
            ]
        )
        play_session_id = _first_nonempty_str(
            [
                selected.get("play_session_id"),
                _extract_play_session_id_from_url(normalized_url),
            ]
        )
        transcode_device_id = _first_nonempty_str(
            [
                selected.get("device_id"),
                _extract_device_id_from_url(normalized_url),
            ]
        )
        item: dict[str, object] = {
            "url": normalized_url,
            "title": f"Jellyfin item {item_id}",
            "provider": "jellyfin",
            "jellyfin_item_id": item_id,
            **({"browse_server_id": "external"} if not same_configured_origin else {}),
            **(
                {"_jellyfin_metadata_user_id": effective_user_id}
                if effective_user_id
                else {}
            ),
            **(
                {"jellyfin_controlling_user_id": effective_user_id}
                if effective_user_id and jellyfin_receiver.is_server_user_id(effective_user_id)
                else {}
            ),
            **({"jellyfin_media_source_id": media_source_id} if media_source_id else {}),
            **({"jellyfin_play_session_id": play_session_id} if play_session_id else {}),
            **({"jellyfin_transcode_device_id": transcode_device_id} if transcode_device_id else {}),
            **(
                {"jellyfin_audio_stream_index": effective_audio_idx}
                if effective_audio_idx is not None and str(effective_audio_idx) != ""
                else {}
            ),
            **(
                {"jellyfin_subtitle_stream_index": effective_sub_idx}
                if effective_sub_idx is not None and str(effective_sub_idx) != ""
                else {}
            ),
            "jellyfin_stream_mode": str(selected.get("mode") or "direct"),
            "jellyfin_stream_reason": str(selected.get("reason") or ""),
        }
        # A cast already fetched the user-scoped catalog record. Only use it
        # for that item on the configured server, never for a foreign share.
        if (
            same_configured_origin and item_detail
            and item_detail.get("item_id") == item_id
            and item_detail.get("type") in {"movie", "episode"}
            and item_detail.get("title")
        ):
            meta = {**item_detail, "channel": item_detail.get("subtitle")}
        elif same_configured_origin or link_api_key:
            meta = jellyfin_receiver.get_item_metadata(
                item_id,
                token_override=token,
                server_url_override=server_url,
                user_id_override=effective_user_id,
            )
        else:
            meta = {}
        if isinstance(meta, dict):
            title = str(meta.get("title") or "").strip()
            channel = str(meta.get("channel") or "").strip()
            thumb = str(meta.get("thumbnail") or "").strip()
            if title:
                item["title"] = title
            if channel:
                item["channel"] = channel
            if thumb:
                item["thumbnail"] = thumb
            if start_pos is None:
                try:
                    rp = meta.get("resume_pos")
                    if rp is not None:
                        item["resume_pos"] = float(rp)
                except Exception:
                    pass
        if start_pos is not None:
            try:
                item["resume_pos"] = float(start_pos)
            except Exception:
                pass
        return attach_local_thumbnail(item)
    # Non-Jellyfin path: existing resolver behavior.
    try:
        return resolver.make_item(shared, lightweight=lightweight)
    except TypeError:
        # Compatibility for tests/patches that mock make_item(url) without kwargs.
        return resolver.make_item(shared)


def reset_command_state() -> None:
    with _JELLYFIN_PLAY_DEBOUNCE_LOCK:
        _JELLYFIN_LAST_PLAY.update({"ts": 0.0, "url": "", "item_id": "", "start_pos": None})
    with _JELLYFIN_COMMAND_DEDUPE_LOCK:
        _JELLYFIN_RECENT_COMMAND_IDS.clear()
    with _JELLYFIN_UI_ACTION_DEDUPE_LOCK:
        _JELLYFIN_LAST_UI_ACTION.update(
            {"ts": 0.0, "command": "", "item_id": "", "resume_pos": None}
        )
    _reset_user_watch_sync_state()


def is_duplicate_command(command_id: str) -> bool:
    cid = str(command_id or "").strip()
    if not cid:
        return False
    ttl = max(1.0, float(os.getenv("RELAYTV_JELLYFIN_COMMAND_ID_TTL_SEC", "30")))
    now_ts = time.time()
    with _JELLYFIN_COMMAND_DEDUPE_LOCK:
        # prune expired ids
        expired = [k for k, ts in _JELLYFIN_RECENT_COMMAND_IDS.items() if (now_ts - ts) > ttl]
        for k in expired:
            _JELLYFIN_RECENT_COMMAND_IDS.pop(k, None)
        if cid in _JELLYFIN_RECENT_COMMAND_IDS:
            _JELLYFIN_RECENT_COMMAND_IDS[cid] = now_ts
            return True
        _JELLYFIN_RECENT_COMMAND_IDS[cid] = now_ts
        return False


def should_suppress_duplicate_play(url: str, item_id: str, start_pos: float | None) -> bool:
    window_sec = max(0.0, float(os.getenv("RELAYTV_JELLYFIN_PLAY_DEBOUNCE_SEC", "1.5")))
    if window_sec <= 0:
        return False
    now_ts = time.time()
    with _JELLYFIN_PLAY_DEBOUNCE_LOCK:
        last_ts = float(_JELLYFIN_LAST_PLAY.get("ts") or 0.0)
        if now_ts - last_ts > window_sec:
            _JELLYFIN_LAST_PLAY.update(
                {"ts": now_ts, "url": url, "item_id": item_id, "start_pos": start_pos}
            )
            return False
        same_url = str(_JELLYFIN_LAST_PLAY.get("url") or "") == str(url or "")
        same_item = str(_JELLYFIN_LAST_PLAY.get("item_id") or "") == str(item_id or "")
        last_start = _JELLYFIN_LAST_PLAY.get("start_pos")
        try:
            delta = (
                abs(float(last_start) - float(start_pos))
                if (last_start is not None and start_pos is not None)
                else 0.0
            )
        except Exception:
            delta = 0.0
        same_start = (last_start is None and start_pos is None) or (delta < 1.0)
        suppressed = same_url and (same_item or (not item_id)) and same_start
        _JELLYFIN_LAST_PLAY.update(
            {"ts": now_ts, "url": url, "item_id": item_id, "start_pos": start_pos}
        )
        return suppressed


def should_suppress_duplicate_ui_action(
    command: str, item_id: str, resume_pos: float | None
) -> bool:
    window_sec = max(0.0, float(os.getenv("RELAYTV_JELLYFIN_UI_ACTION_DEDUPE_SEC", "1.5")))
    if window_sec <= 0:
        return False
    now_ts = time.time()
    norm_cmd = str(command or "").strip().lower()
    norm_item_id = canonical_item_id(item_id)
    with _JELLYFIN_UI_ACTION_DEDUPE_LOCK:
        last_ts = float(_JELLYFIN_LAST_UI_ACTION.get("ts") or 0.0)
        if now_ts - last_ts > window_sec:
            _JELLYFIN_LAST_UI_ACTION.update(
                {
                    "ts": now_ts,
                    "command": norm_cmd,
                    "item_id": norm_item_id,
                    "resume_pos": resume_pos,
                }
            )
            return False
        same_cmd = str(_JELLYFIN_LAST_UI_ACTION.get("command") or "") == norm_cmd
        same_item = str(_JELLYFIN_LAST_UI_ACTION.get("item_id") or "") == norm_item_id
        last_resume = _JELLYFIN_LAST_UI_ACTION.get("resume_pos")
        try:
            delta = (
                abs(float(last_resume) - float(resume_pos))
                if (last_resume is not None and resume_pos is not None)
                else 0.0
            )
        except Exception:
            delta = 0.0
        same_resume = (last_resume is None and resume_pos is None) or (delta < 1.0)
        suppressed = same_cmd and same_item and same_resume
        _JELLYFIN_LAST_UI_ACTION.update(
            {"ts": now_ts, "command": norm_cmd, "item_id": norm_item_id, "resume_pos": resume_pos}
        )
        return suppressed


def _playlist_entry_display_fields(
    entry: dict,
    iid: str,
    *,
    api_key: str,
    server_url: str,
    user_id_override: str = "",
) -> dict[str, str]:
    """
    Return display metadata (title/channel/thumbnail) for a playlist queue
    entry. Playlist payloads (series play-all, Jellyfin app casts) often carry
    bare item ids, so fall back to the catalog like the single-item path does.
    """
    title = str(entry.get("title") or "").strip()
    channel = ""
    thumbnail = ""
    if not title:
        try:
            meta = jellyfin_receiver.get_item_metadata(
                iid,
                token_override=api_key,
                server_url_override=server_url,
                user_id_override=user_id_override,
            )
        except Exception:
            meta = None
        if isinstance(meta, dict):
            title = str(meta.get("title") or "").strip()
            channel = str(meta.get("channel") or "").strip()
            thumbnail = str(meta.get("thumbnail") or "").strip()
    out = {"title": title or f"Jellyfin item {iid}"}
    if channel:
        out["channel"] = channel
    if thumbnail:
        out["thumbnail"] = thumbnail
    return out


class _QueueDedupeTracker:
    """Track already-active and already-queued Jellyfin items/media-sources for queue dedupe."""

    def __init__(self) -> None:
        self.item_media: dict[str, set[str]] = {}
        self.urls: set[str] = set()

    @classmethod
    def from_state(cls, now: object, queue: object) -> "_QueueDedupeTracker":
        tracker = cls()
        if isinstance(now, dict):
            tracker.remember(
                now.get("jellyfin_item_id"),
                now.get("url"),
                now.get("jellyfin_media_source_id"),
            )
        for existing in list(queue or ()):
            if isinstance(existing, dict):
                tracker.remember(
                    existing.get("jellyfin_item_id"),
                    existing.get("url"),
                    existing.get("jellyfin_media_source_id"),
                )
            else:
                tracker.remember("", existing, "")
        return tracker

    def remember(self, iid_raw: object, url_raw: object, mid_raw: object = "") -> None:
        iid = canonical_item_id(iid_raw)
        if not iid:
            iid = extract_item_id_from_url(str(url_raw or ""))
        mid = canonical_media_source_id(mid_raw)
        if not mid:
            mid = canonical_media_source_id(extract_media_source_id_from_url(str(url_raw or "")))
        if iid:
            self.item_media.setdefault(iid, set()).add(mid)
        key = canonical_url_key(str(url_raw or ""))
        if key:
            self.urls.add(key)

    def seen(self, iid_raw: object, url_raw: object, mid_raw: object = "") -> bool:
        url_s = str(url_raw or "")
        iid = canonical_item_id(iid_raw)
        if not iid:
            iid = extract_item_id_from_url(url_s)
        mid = canonical_media_source_id(mid_raw)
        if not mid:
            mid = canonical_media_source_id(extract_media_source_id_from_url(url_s))
        if iid:
            seen_mids = self.item_media.get(iid)
            if seen_mids:
                # Allow distinct known media-source variants; blank collapses any variant.
                if not mid or mid in seen_mids or "" in seen_mids:
                    return True
        key = canonical_url_key(url_s)
        return bool(key and key in self.urls)


def _build_deferred_jellyfin_queue_entries(
    entries: list[dict[str, str]],
    *,
    dedupe: _QueueDedupeTracker,
    server_url: str,
    api_key: str,
    command_user_id: str,
    explicit_audio_idx: str,
    explicit_sub_idx: str,
    still_owned: Callable[[], bool] | None = None,
    check_cancel: bool = False,
) -> tuple[list[dict[str, object]], bool]:
    """Build deduped deferred ``jellyfin.invalid`` queue entries without N+1 ``PlaybackInfo``."""
    missing_ids: list[str] = []
    seen_missing: set[str] = set()
    for entry in entries:
        iid = str(entry.get("id") or "").strip()
        if not iid:
            continue
        q_mid = str(entry.get("media_source_id") or "").strip()
        sentinel_url = media_identity.build_jellyfin_sentinel_url(iid, media_source_id=q_mid)
        if dedupe.seen(iid, sentinel_url, q_mid):
            continue
        if not str(entry.get("title") or "").strip() and iid not in seen_missing:
            seen_missing.add(iid)
            missing_ids.append(iid)

    batch_meta: dict[str, dict[str, object]] = {}
    if missing_ids:
        try:
            fetched = jellyfin_receiver.get_items_metadata_batch(
                missing_ids,
                token_override=api_key,
                server_url_override=server_url,
                user_id_override=command_user_id,
            )
            if isinstance(fetched, dict):
                batch_meta = fetched
        except Exception:
            batch_meta = {}

    queued: list[dict[str, object]] = []
    enrich_missing_titles = len(missing_ids) <= 4
    for entry in entries:
        if check_cancel and callable(still_owned):
            if not still_owned():
                return [], True
            with playback_service.queue_commit():
                pass
        iid = str(entry.get("id") or "").strip()
        if not iid:
            continue
        q_mid = str(entry.get("media_source_id") or "").strip()
        sentinel_url = media_identity.build_jellyfin_sentinel_url(iid, media_source_id=q_mid)
        if dedupe.seen(iid, sentinel_url, q_mid):
            continue
        if check_cancel and callable(still_owned):
            if not still_owned():
                return [], True
            with playback_service.queue_commit():
                pass
        entry_title = str(entry.get("title") or "").strip()
        meta = batch_meta.get(iid) if not entry_title else None
        if entry_title:
            q_display: dict[str, str] = {"title": entry_title}
        elif isinstance(meta, dict) and meta:
            m_mid = str(meta.get("media_source_id") or "").strip()
            if not q_mid and m_mid:
                q_mid = m_mid
                sentinel_url = media_identity.build_jellyfin_sentinel_url(
                    iid, media_source_id=q_mid
                )
                if dedupe.seen(iid, sentinel_url, q_mid):
                    continue
            m_title = str(meta.get("title") or "").strip()
            m_channel = str(meta.get("channel") or "").strip()
            m_thumb = str(meta.get("thumbnail") or "").strip()
            q_display = {"title": m_title or f"Jellyfin item {iid}"}
            if m_channel:
                q_display["channel"] = m_channel
            if m_thumb:
                q_display["thumbnail"] = m_thumb
        elif enrich_missing_titles:
            q_display = _playlist_entry_display_fields(
                entry,
                iid,
                api_key=api_key,
                server_url=server_url,
                user_id_override=command_user_id,
            )
        else:
            q_display = {"title": f"Jellyfin item {iid}"}
        queued.append(
            {
                "url": sentinel_url,
                **q_display,
                "provider": "jellyfin",
                "jellyfin_item_id": iid,
                "_jellyfin_deferred_resolve": True,
                **(
                    {"jellyfin_controlling_user_id": command_user_id}
                    if command_user_id
                    else {}
                ),
                **(
                    {"_jellyfin_metadata_user_id": command_user_id}
                    if command_user_id
                    else {}
                ),
                **({"jellyfin_media_source_id": q_mid} if q_mid else {}),
                **(
                    {"jellyfin_audio_stream_index": explicit_audio_idx}
                    if explicit_audio_idx is not None and str(explicit_audio_idx) != ""
                    else {}
                ),
                **(
                    {"jellyfin_subtitle_stream_index": explicit_sub_idx}
                    if explicit_sub_idx is not None and str(explicit_sub_idx) != ""
                    else {}
                ),
            }
        )
        dedupe.remember(iid, sentinel_url, q_mid)
    return queued, False


def handle_command(
    req: CommandReqLike,
    *,
    controls: dict,
    ui: dict,
    guard=None,
    command_source: CommandSource = "http_api",
):
    """Normalized Jellyfin command ingress (v1: Play/Stop/Pause/Resume/Seek/Next).

    ``controls`` maps stop/pause/resume/seek/next/previous/set_volume/mute
    to route-side playback control callables; ``ui`` provides toast,
    notification_display_sec, queue_event, and jellyfin_event callbacks.
    Route-facing side effects stay behind these seams so the service never
    imports the routes package.
    """
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")):
        raise HTTPException(status_code=503, detail="jellyfin integration disabled")

    def still_owned() -> bool:
        """Is the connection that sent this command still the live one?

        Resolving an item takes several network round trips and starting mpv
        takes 6-12s on a Pi, none of which can be cancelled. A disconnect or
        server switch in that window cannot stop the command, so the check
        happens again immediately before anything touches the player: a
        command from a server we have since left must not start playback.
        """
        if guard is None:
            return True
        try:
            return bool(guard())
        except Exception:
            return True

    action = normalize_action(req.action, req.payload)
    jellyfin_receiver.mark_command(action)
    jellyfin_receiver.mark_heartbeat()
    command_id = extract_command_id(req)
    if is_duplicate_command(command_id):
        return {"ok": True, "action": action or "unknown", "suppressed_duplicate_command": True}
    raw_command_user_id = ""
    if isinstance(req.payload, dict):
        raw_command_user_id = _first_nonempty_str(
            [
                req.payload.get("ControllingUserId"),
                req.payload.get("controlling_user_id"),
            ]
        )
    command_user_id = _authorize_command_user_id(
        raw_command_user_id,
        command_source=command_source,
        server_status=st,
    )

    try:
        if action == "play":
            source_url = (req.url or "").strip()
            playlist_items = extract_playlist_items(req.payload)
            item_ids = [it.get("id", "") for it in playlist_items if isinstance(it, dict)]
            play_mode = extract_play_mode(req.payload)
            if not source_url:
                source_url = extract_play_url(req.payload)
            item_id = extract_item_id(req.payload)
            if not item_id and item_ids:
                item_id = item_ids[0]
            requested_item_id = str(item_id or "").strip()
            media_source_id = extract_media_source_id(req.payload)
            explicit_audio_idx = extract_audio_stream_index(req.payload)
            explicit_sub_idx = extract_subtitle_stream_index(req.payload)
            try:
                settings_snapshot = state.get_settings()
            except Exception:
                settings_snapshot = {}
            auth_token = catalog_token()
            pref_audio_idx = ""
            pref_sub_idx = ""
            resolved_detail: dict[str, object] = {}
            is_queue_only_cmd = play_mode in ("playnext", "playlast") and bool(player.is_playing())
            if item_id:
                resolved_item = resolve_playable_item(
                    item_id,
                    media_source_id=media_source_id,
                    user_id_override=command_user_id,
                )
                item_id = str(resolved_item.get("item_id") or item_id).strip()
                resolved_detail = (
                    resolved_item.get("detail")
                    if isinstance(resolved_item.get("detail"), dict)
                    else {}
                )
                media_source_id = _first_nonempty_str(
                    [
                        resolved_item.get("media_source_id")
                        if isinstance(resolved_item, dict)
                        else "",
                        media_source_id,
                    ]
                )
                if requested_item_id and item_id and item_id != requested_item_id:
                    if item_ids and item_ids[0] == requested_item_id:
                        item_ids[0] = item_id
                    if (
                        playlist_items
                        and isinstance(playlist_items[0], dict)
                        and str(playlist_items[0].get("id") or "").strip() == requested_item_id
                    ):
                        playlist_items[0] = {
                            **playlist_items[0],
                            "id": item_id,
                            "media_source_id": media_source_id
                            or str(playlist_items[0].get("media_source_id") or "").strip(),
                        }
                if not is_queue_only_cmd:
                    if resolved_detail:
                        sub_tags, sub_off = _effective_sub_lang_pref(settings_snapshot)
                        pref_audio_idx, pref_sub_idx = _indices_from_detail(
                            _project_detail_media_source(resolved_detail, media_source_id),
                            _effective_audio_lang_list(settings_snapshot), sub_tags, sub_off,
                        )
                    else:
                        pref_audio_idx, pref_sub_idx = _preferred_indices_for_item(
                            item_id, user_id_override=command_user_id, media_source_id=media_source_id
                        )
                    if not media_source_id:
                        if not resolved_detail:
                            try:
                                resolved_detail = _get_item_detail_for_source(
                                    item_id, user_id_override=command_user_id
                                )
                            except Exception:
                                resolved_detail = {}
                        media_source_id = _first_nonempty_str(
                            [resolved_detail.get("media_source_id"), resolved_detail.get("MediaSourceId")]
                        )

            # If a play command explicitly asks to queue and we are already playing,
            # enqueue deferred sentinel references without N+1 PlaybackInfo calls.
            if is_queue_only_cmd:
                server_base = str(st.get("server_url") or "").strip()
                dedupe = _QueueDedupeTracker.from_state(state.NOW_PLAYING, state.QUEUE)
                queued: list[dict[str, object]] = []
                is_foreign_raw_url = bool(
                    source_url
                    and not _belongs_to_primary_jellyfin(
                        {"url": source_url}, configured_server_url=server_base
                    )
                )
                if playlist_items and not is_foreign_raw_url:
                    queued, _ = _build_deferred_jellyfin_queue_entries(
                        playlist_items,
                        dedupe=dedupe,
                        server_url=server_base,
                        api_key=auth_token,
                        command_user_id=command_user_id,
                        explicit_audio_idx=explicit_audio_idx,
                        explicit_sub_idx=explicit_sub_idx,
                    )
                elif item_id and not is_foreign_raw_url:
                    queued, _ = _build_deferred_jellyfin_queue_entries(
                        [{"id": item_id, "title": "", "media_source_id": media_source_id}],
                        dedupe=dedupe,
                        server_url=server_base,
                        api_key=auth_token,
                        command_user_id=command_user_id,
                        explicit_audio_idx=explicit_audio_idx,
                        explicit_sub_idx=explicit_sub_idx,
                    )
                elif source_url:
                    norm_src = normalize_source_url(
                        source_url, server_url=server_base, api_key=auth_token
                    )
                    q_item = (
                        smart_item_from_url(norm_src, user_id_override=command_user_id)
                        if command_user_id
                        else smart_item_from_url(norm_src)
                    )
                    q_title = str(q_item.get("title") or "") if isinstance(q_item, dict) else ""
                    q_channel = str(q_item.get("channel") or "") if isinstance(q_item, dict) else ""
                    src_mid = _first_nonempty_str(
                        [
                            media_source_id,
                            q_item.get("jellyfin_media_source_id")
                            if isinstance(q_item, dict)
                            else "",
                            extract_media_source_id_from_url(norm_src),
                        ]
                    )
                    if not dedupe.seen(item_id, norm_src, src_mid):
                        queued.append(
                            {
                                "url": norm_src,
                                "title": q_title
                                or (f"Jellyfin item {item_id}" if item_id else "Jellyfin item"),
                                "provider": "jellyfin",
                                **({"channel": q_channel} if q_channel else {}),
                                **(
                                    {"thumbnail": q_item.get("thumbnail")}
                                    if isinstance(q_item, dict) and q_item.get("thumbnail")
                                    else {}
                                ),
                                **(
                                    {"thumbnail_local": q_item.get("thumbnail_local")}
                                    if isinstance(q_item, dict) and q_item.get("thumbnail_local")
                                    else {}
                                ),
                                **({"jellyfin_item_id": item_id} if item_id else {}),
                                **(
                                    {"jellyfin_controlling_user_id": command_user_id}
                                    if command_user_id
                                    else {}
                                ),
                                **(
                                    {"_jellyfin_metadata_user_id": command_user_id}
                                    if command_user_id
                                    else {}
                                ),
                                **({"jellyfin_media_source_id": src_mid} if src_mid else {}),
                                **(
                                    {"jellyfin_audio_stream_index": explicit_audio_idx}
                                    if explicit_audio_idx is not None
                                    and str(explicit_audio_idx) != ""
                                    else {}
                                ),
                                **(
                                    {"jellyfin_subtitle_stream_index": explicit_sub_idx}
                                    if explicit_sub_idx is not None and str(explicit_sub_idx) != ""
                                    else {}
                                ),
                            }
                        )
                        dedupe.remember(item_id, norm_src, src_mid)
                if queued and not still_owned():
                    logger.info(
                        "jellyfin_command_discarded action=queue_only reason=session_retired"
                    )
                    return {"ok": False, "action": "queue_only", "reason": "session_retired"}
                if queued:
                    with playback_service.queue_commit():
                        if play_mode == "playnext":
                            state.QUEUE[:0] = queued
                        else:
                            state.QUEUE.extend(queued)
                        qlen = len(state.QUEUE)
                        queue_snapshot = list(state.QUEUE)
                    try:
                        state.persist_queue()
                    except Exception:
                        pass
                    try:
                        player.prime_mpv_up_next_from_queue(force=True)
                    except Exception:
                        pass
                    try:
                        lead = queued[0] if isinstance(queued[0], dict) else {}
                        lead_title = str((lead or {}).get("title") or "").strip()
                        queued_count = len(queued)
                        if queued_count > 1:
                            qtext = f"Queued {queued_count} items"
                        else:
                            qtext = f"Queued next: {lead_title or 'item'}"
                        ui["toast"](
                            text=qtext,
                            duration=ui["notification_display_sec"](),
                            level="info",
                            icon="share",
                            media_item=lead,
                            image_url=(lead.get("thumbnail") if isinstance(lead, dict) else None),
                        )
                    except Exception:
                        pass
                    emit_progress_hint()
                    ui["queue_event"](
                        "jellyfin_queue", queue=queue_snapshot, queue_length=qlen, source="jellyfin"
                    )
                    ui["jellyfin_event"](
                        "queue_only",
                        refresh_active_tab=True,
                        refresh_status=True,
                        reason=play_mode,
                    )
                    return {
                        "ok": True,
                        "action": "queue_only",
                        "queue_mode": play_mode,
                        "queued": len(queued),
                        "queue_length": qlen,
                    }
            audio_stream_index = explicit_audio_idx or pref_audio_idx
            subtitle_stream_index = explicit_sub_idx or pref_sub_idx
            if not source_url and item_id:
                source_url = build_item_stream_url(
                    item_id,
                    server_url=str(st.get("server_url") or ""),
                    api_key=auth_token,
                    media_source_id=media_source_id,
                    audio_stream_index=audio_stream_index,
                    subtitle_stream_index=subtitle_stream_index,
                )
            source_url = normalize_source_url(
                source_url,
                server_url=str(st.get("server_url") or ""),
                api_key=auth_token,
            )
            source_url = apply_stream_params(
                source_url,
                audio_stream_index=audio_stream_index,
                subtitle_stream_index=subtitle_stream_index,
            )
            source_url = apply_media_source_param(source_url, media_source_id=media_source_id)
            if not media_source_id:
                media_source_id = extract_media_source_id_from_url(source_url)
            selected_stream: dict[str, str] = {
                "mode": "direct",
                "reason": "",
                "media_source_id": media_source_id,
            }
            if item_id:
                selected_stream = select_playback_url(
                    item_id=item_id,
                    source_url=source_url,
                    server_url=str(st.get("server_url") or ""),
                    api_key=auth_token,
                    media_source_id=media_source_id,
                    audio_stream_index=audio_stream_index,
                    subtitle_stream_index=subtitle_stream_index,
                    settings=settings_snapshot,
                    item_detail=resolved_detail,
                    user_id_override=command_user_id,
                )
                source_url = normalize_source_url(
                    str(selected_stream.get("url") or source_url),
                    server_url=str(st.get("server_url") or ""),
                    api_key=auth_token,
                )
                source_url = apply_stream_params(
                    source_url,
                    audio_stream_index=audio_stream_index,
                    subtitle_stream_index=subtitle_stream_index,
                )
                media_source_id = _first_nonempty_str(
                    [
                        str(selected_stream.get("media_source_id") or "").strip(),
                        extract_media_source_id_from_url(source_url),
                        media_source_id,
                    ]
                )
            if not source_url:
                raise HTTPException(status_code=400, detail="play command requires url")
            start_sec = extract_start_seconds(req)
            try:
                suppress_recent_stop = bool(
                    getattr(player, "recent_jellyfin_stop_matches", lambda **_: False)(
                        item_id=item_id,
                        source_url=source_url,
                        media_source_id=media_source_id,
                    )
                )
            except Exception:
                suppress_recent_stop = False
            if suppress_recent_stop and (start_sec is None or float(start_sec) <= 1.0):
                return {
                    "ok": True,
                    "action": "play",
                    "suppressed_recent_stop_replay": True,
                    "now_playing": state.NOW_PLAYING,
                }
            if not still_owned():
                logger.info("jellyfin_command_discarded action=play reason=session_retired")
                return {"ok": False, "action": "play", "reason": "session_retired"}
            with playback_service.queue_commit():
                pass
            if should_suppress_duplicate_play(source_url, item_id, start_sec):
                return {
                    "ok": True,
                    "action": "play",
                    "suppressed_duplicate": True,
                    "now_playing": state.NOW_PLAYING,
                }
            stopped_payload = None
            replaced_now = None
            if play_mode == "playnow":
                cur = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
                if isinstance(cur, dict) and bool(player.is_playing()):
                    cur_copy = dict(cur)
                    cur_item_id = canonical_item_id(cur_copy.get("jellyfin_item_id"))
                    cur_url_key = canonical_url_key(cur_copy.get("url"))
                    next_item_id = canonical_item_id(item_id)
                    next_url_key = canonical_url_key(source_url)
                    replacing = False
                    if cur_item_id and next_item_id:
                        replacing = cur_item_id != next_item_id
                    elif cur_url_key and next_url_key:
                        replacing = cur_url_key != next_url_key
                    if replacing:
                        pos = None
                        dur = None
                        try:
                            with player.MPV_LOCK:
                                pos = player.mpv_get("time-pos")
                                dur = player.mpv_get("duration")
                        except Exception:
                            pos = None
                            dur = None
                        stopped_payload = stopped_snapshot_from_now(cur_copy, pos, dur)
                        replaced_now = cur_copy
            clear_queue_for_play = play_mode == "playnow"
            if not still_owned():
                logger.info("jellyfin_command_discarded action=play reason=session_retired")
                return {"ok": False, "action": "play", "reason": "session_retired"}
            with playback_service.queue_commit():
                pass
            playback_service.suppress_auto_next(2.0)
            # Pass the already-selected stream into smart_item_from_url so we
            # never hit POST /PlaybackInfo twice and orphan PlaySessionId A.
            preselected_for_smart = (
                dict(selected_stream, url=source_url, media_source_id=media_source_id)
                if item_id
                else None
            )
            smart_kwargs: dict[str, object] = {"start_pos": start_sec}
            if command_user_id:
                smart_kwargs["user_id_override"] = command_user_id
            if preselected_for_smart is not None:
                try:
                    sig = inspect.signature(smart_item_from_url)
                    if "preselected_stream" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        smart_kwargs["preselected_stream"] = preselected_for_smart
                    if resolved_detail and "item_detail" in sig.parameters:
                        smart_kwargs["item_detail"] = resolved_detail
                except (TypeError, ValueError):
                    pass
            play_item_payload = smart_item_from_url(source_url, **smart_kwargs)
            if not still_owned():
                logger.info("jellyfin_command_discarded action=play reason=session_retired")
                return {"ok": False, "action": "play", "reason": "session_retired"}
            with playback_service.queue_commit():
                pass
            play_target = play_item_payload if isinstance(play_item_payload, dict) else source_url
            if isinstance(play_target, dict):
                play_target["jellyfin_item_id"] = item_id
                if command_user_id:
                    play_target["jellyfin_controlling_user_id"] = command_user_id
                    play_target["_jellyfin_metadata_user_id"] = command_user_id
                if media_source_id:
                    play_target["jellyfin_media_source_id"] = media_source_id
                play_target["jellyfin_stream_mode"] = str(selected_stream.get("mode") or "direct")
                play_target["jellyfin_stream_reason"] = str(selected_stream.get("reason") or "")
                if audio_stream_index is not None:
                    play_target["jellyfin_audio_stream_index"] = audio_stream_index
                if subtitle_stream_index is not None:
                    play_target["jellyfin_subtitle_stream_index"] = subtitle_stream_index
                if (
                    isinstance(stopped_payload, dict)
                    and stopped_payload
                    and isinstance(replaced_now, dict)
                ):
                    replaced_psid = _first_nonempty_str(
                        [
                            replaced_now.get("jellyfin_play_session_id"),
                            _extract_play_session_id_from_url(str(replaced_now.get("url") or "")),
                        ]
                    )
                    play_target["_jellyfin_replaced_item_key"] = (
                        str(replaced_now.get("jellyfin_item_id") or "").strip(),
                        replaced_psid,
                        str(replaced_now.get("browse_server_id") or "").strip(),
                    )
            # Claimed here rather than read back afterwards: a Stop landing
            # between play_now returning and a read would hand us its own
            # generation, and everything below would then overwrite it.
            play_intent = playback_service.claim_playback_intent()
            player.clear_last_play_superseded()
            now = playback_service.play_now(
                play_target,
                use_resolver=bool(req.use_ytdlp),
                cec=False,
                clear_queue=clear_queue_for_play,
                mode="jellyfin_play",
                start_pos=start_sec,
                playback_intent=play_intent,
            )
            # A superseded call returns the current owner's item, which may be
            # empty or belong to a third play. Use this call's publication record.
            published_replacement = (
                player.last_play_published()
                if player.last_play_superseded()
                else isinstance(now, dict) and bool(now)
            )
            superseded = False
            # Preserve Jellyfin identifiers for progress/session reporting.
            if isinstance(now, dict):
                now = dict(now)
                if isinstance(play_item_payload, dict):
                    now = merge_playback_metadata(now, play_item_payload)
                if item_id:
                    now["jellyfin_item_id"] = item_id
                    if command_user_id:
                        now["jellyfin_controlling_user_id"] = command_user_id
                        now["_jellyfin_metadata_user_id"] = command_user_id
                    if media_source_id:
                        now["jellyfin_media_source_id"] = media_source_id
                    now["jellyfin_stream_mode"] = str(selected_stream.get("mode") or "direct")
                    now["jellyfin_stream_reason"] = str(selected_stream.get("reason") or "")
                    play_session_id = _first_nonempty_str(
                        [
                            _extract_play_session_id_from_url(str(now.get("url") or "")),
                            selected_stream.get("play_session_id"),
                            _extract_play_session_id_from_url(source_url),
                            (req.payload or {}).get("play_session_id")
                            if isinstance(req.payload, dict)
                            else "",
                            (req.payload or {}).get("PlaySessionId")
                            if isinstance(req.payload, dict)
                            else "",
                        ]
                    )
                    if play_session_id:
                        now["jellyfin_play_session_id"] = play_session_id
                    transcode_device_id = _first_nonempty_str(
                        [
                            _extract_device_id_from_url(str(now.get("url") or "")),
                            selected_stream.get("device_id"),
                            _extract_device_id_from_url(source_url),
                        ]
                    )
                    if transcode_device_id:
                        now["jellyfin_transcode_device_id"] = transcode_device_id
                    # Reuse the detail fetched before playback. Going back to
                    # the server here would hold a stale ``now`` for seconds;
                    # when there is no detail to reuse, the startup-track
                    # worker fills it in under this same intent.
                    now = enrich_now_stream_metadata(
                        now,
                        detail=_project_detail_media_source(resolved_detail, media_source_id),
                        audio_stream_index=audio_stream_index,
                        subtitle_stream_index=subtitle_stream_index,
                    )
                published_now = now
                superseded = not player.apply_playback_intent(
                    play_intent, lambda: playback_service.update_now_playing(published_now)
                )
            else:
                superseded = not player.playback_intent_current(play_intent)
            # Playlist-style play command support: enqueue remaining ItemIds.
            cancelled_remaining = False
            if superseded:
                # The rest of the list belonged to a play that no longer owns
                # the TV; it must not trail behind a Stop or someone else's cast.
                cancelled_remaining = bool(item_ids and len(item_ids) > 1)
            elif item_ids and len(item_ids) > 1:
                extra_items = (
                    playlist_items[1:]
                    if len(playlist_items) > 1
                    else [{"id": iid, "title": "", "media_source_id": ""} for iid in item_ids[1:]]
                )
                dedupe = _QueueDedupeTracker.from_state(now, state.QUEUE)
                try:
                    queued, cancelled = _build_deferred_jellyfin_queue_entries(
                        extra_items,
                        dedupe=dedupe,
                        server_url=str(st.get("server_url") or ""),
                        api_key=auth_token,
                        command_user_id=command_user_id,
                        explicit_audio_idx=explicit_audio_idx,
                        explicit_sub_idx=explicit_sub_idx,
                        still_owned=still_owned,
                        check_cancel=True,
                    )
                    if cancelled:
                        cancelled_remaining = True
                        queued = []
                    elif queued and not still_owned():
                        cancelled_remaining = True
                        queued = []
                    queue_snapshot: list[dict] = []

                    def _commit_remaining() -> None:
                        with playback_service.queue_commit():
                            state.QUEUE.extend(queued)
                            queue_snapshot.extend(state.QUEUE)

                    if queued and not player.apply_playback_intent(
                        play_intent, _commit_remaining
                    ):
                        cancelled_remaining = True
                        queued = []
                    if queued:
                        try:
                            state.persist_queue()
                        except Exception:
                            pass
                        try:
                            player.prime_mpv_up_next_from_queue(force=True)
                        except Exception:
                            pass
                        ui["queue_event"](
                            "jellyfin_playlist",
                            queue=queue_snapshot,
                            queue_length=len(queue_snapshot),
                            source="jellyfin",
                        )
                except playback_service.QueueImportCancelled:
                    cancelled_remaining = True
                    queued = []

            def _announce_playback() -> None:
                if isinstance(stopped_payload, dict) and stopped_payload:
                    emit_stopped_payload(
                        stopped_payload,
                        now=replaced_now,
                        playback_intent=play_intent,
                        intent_is_current=True,
                    )
                emit_playback_start_hint()

            # Both reports advance the shared outbound sequence, so a retired
            # play announcing itself would silence the start or stopped report
            # of whatever replaced it. If B already published and superseded
            # before announcing, still dispatch A's historical stop/encoding
            # cleanup so A is never orphaned.
            if superseded or not player.apply_playback_intent(play_intent, _announce_playback):
                if (
                    published_replacement
                    and isinstance(stopped_payload, dict)
                    and stopped_payload
                    and isinstance(replaced_now, dict)
                ):
                    emit_stopped_payload(
                        stopped_payload,
                        now=replaced_now,
                        playback_intent=play_intent,
                        intent_is_current=False,
                    )
                logger.info("jellyfin_play_superseded item_id=%s", item_id)
                current = state.NOW_PLAYING
                return {
                    "ok": True,
                    "action": "play",
                    "now_playing": current if isinstance(current, dict) else None,
                    "superseded": True,
                    **({"cancelled": True, "queued_count": 0} if cancelled_remaining else {}),
                }
            ui["jellyfin_event"](
                "play", refresh_active_tab=True, refresh_status=True, reason=play_mode or "play"
            )
            if cancelled_remaining:
                return {
                    "ok": True,
                    "action": "play",
                    "now_playing": now,
                    "cancelled": True,
                    "queued_count": 0,
                }
            return {"ok": True, "action": "play", "now_playing": now}

        if not still_owned():
            logger.info(
                "jellyfin_command_discarded action=%s reason=session_retired", action or "unknown"
            )
            return {"ok": False, "action": action or "unknown", "reason": "session_retired"}

        if action == "stop":
            res = controls["stop"]()
            return {"ok": True, "action": "stop", "result": res}

        if action == "pause":
            out = {"ok": True, "action": "pause", "result": controls["pause"]()}
            emit_progress_hint()
            return out

        if action in ("resume", "unpause"):
            out = {"ok": True, "action": "resume", "result": controls["resume"]()}
            emit_progress_hint()
            return out

        if action == "play_pause":
            paused = playback_is_paused()
            resolved = "resume" if paused else "pause"
            out = {
                "ok": True,
                "action": resolved,
                "toggled_from": "play_pause",
                "result": controls["resume"]() if paused else controls["pause"](),
            }
            emit_progress_hint()
            return out

        if action == "seek":
            sec = extract_seek_seconds(req)
            if sec is None:
                raise HTTPException(
                    status_code=400, detail="seek command requires start_pos or payload.position"
                )
            out = {"ok": True, "action": "seek", "result": controls["seek"](float(sec))}
            emit_progress_hint()
            return out

        if action in ("rewind", "fast_forward"):
            delta = SKIP_FORWARD_SEC if action == "fast_forward" else -SKIP_BACK_SEC
            out = {
                "ok": True,
                "action": action,
                "seconds": delta,
                "result": controls["seek_relative"](delta),
            }
            emit_progress_hint()
            return out

        if action == "next":
            out = {"ok": True, "action": "next", "result": controls["next"]()}
            emit_progress_hint()
            return out

        if action == "previous":
            out = {"ok": True, "action": "previous", "result": controls["previous"]()}
            emit_progress_hint()
            return out

        if action == "set_volume":
            vol = extract_volume(req)
            if vol is None:
                raise HTTPException(
                    status_code=400,
                    detail="set_volume requires payload.VolumeLevel or payload.volume",
                )
            out = {"ok": True, "action": "set_volume", "result": controls["set_volume"](vol)}
            emit_progress_hint()
            return out

        if action == "mute":
            out = {"ok": True, "action": "mute", "result": controls["mute"](True)}
            emit_progress_hint()
            return out

        if action == "unmute":
            out = {"ok": True, "action": "unmute", "result": controls["mute"](False)}
            emit_progress_hint()
            return out

        if action == "toggle_mute":
            muted = playback_is_muted()
            out = {
                "ok": True,
                "action": "unmute" if muted else "mute",
                "toggled_from": "toggle_mute",
                "result": controls["mute"](not muted),
            }
            emit_progress_hint()
            return out

        raise HTTPException(status_code=400, detail=f"unsupported jellyfin action: {req.action}")
    except HTTPException:
        raise
    except Exception as e:
        sanitized = jellyfin_receiver._sanitize_error_text(e)
        jellyfin_receiver.mark_error(sanitized)
        raise HTTPException(
            status_code=500,
            detail=f"jellyfin command failed: {sanitized or 'unexpected error'}",
        )


jellyfin_receiver.register_progress_provider(_provided_progress_snapshot)
jellyfin_receiver.register_attribution_status_provider(active_cast_user_attributed)
jellyfin_receiver.register_user_progress_hook(
    _on_receiver_progress_payload,
    context_provider=_capture_user_progress_context,
)
