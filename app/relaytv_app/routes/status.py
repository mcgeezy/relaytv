# SPDX-License-Identifier: GPL-3.0-only
"""Status, fast playback snapshots, discovery status, and TV CEC status routes."""

from __future__ import annotations

import os
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from .. import api_auth, cec_automation, cec_commands, cec_controller, cec_policy
from .. import discovery_mdns, playback_service, player, public_media, state
from ..integrations import browse_service, iptv_service, jellyfin_receiver, jellyfin_service
from ._shared import _annotate_queue_items, _annotate_upload_item, _routes_seam
from .capabilities import _runtime_capabilities

router = APIRouter()
_default_ytdl_format = player._effective_ytdl_format


@router.get("/discovery/status")
def discovery_status():
    return {"mdns": discovery_mdns.status()}


@router.get("/tv/status")
def tv_status():
    controller = player.cec_controller_status()
    controller["effective_phys_addr"] = player._our_phys_addr()
    # Controller probing may block while a command invalidates an observation.
    tv = state.get_tv_state()
    return {
        "tv_power_state": tv.get("tv_power_status"),
        "tv_power_age_sec": tv.get("tv_power_age_sec"),
        "active_source_age_sec": tv.get("active_source_age_sec"),
        "tv_power_fresh": cec_policy.fresh(tv.get("tv_power_age_sec")),
        "active_source_fresh": cec_policy.fresh(tv.get("active_source_age_sec")),
        "tv_idle_remaining_sec": cec_automation.worker.remaining(),
        "active_source_phys_addr": tv.get("active_source_phys_addr"),
        "last_cec_event_ts": tv.get("last_event_ts"),
        "last_cec_event": tv.get("last_event"),
        "tv_control_method": tv.get("control_method", "cec-client"),
        "cec_monitor_enabled": player.cec_monitor_enabled(),
        "cec_controller": controller,
        "confidence": tv.get("confidence", {}),
    }


class TvCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal[
        "wake", "standby", "select_input", "volume_up", "volume_down", "mute", "refresh"
    ]
    physical_address: str | None = None
    shortcut: StrictBool = False

    @model_validator(mode="after")
    def validate_command(self):
        if self.shortcut and self.action not in ("wake", "standby"):
            raise ValueError("Only wake and standby support shortcuts.")
        if self.action == "select_input":
            address = (self.physical_address or "").lower()
            if not cec_commands.valid_path(address):
                raise ValueError("Provide a four-digit HDMI input path such as 2000.")
            self.physical_address = address
        elif self.physical_address is not None:
            raise ValueError("Only select_input accepts a physical address.")
        return self


@router.post("/tv/command")
def tv_command(req: TvCommand):
    """Submit one explicit TV control without changing local playback state."""
    if req.shortcut:
        result = cec_automation.worker.send_shortcut(req.action)
        if not result["ok"] and result["reason"] != "cec_write_failed":
            raise HTTPException(status_code=409, detail="cec_shortcut_unavailable")
    else:
        if req.action != "refresh":
            cec_automation.worker.manual_control()
        result = cec_controller.send_tv_command(
            player._cec_bindings(), req.action, physical_address=req.physical_address
        )
    if not result["ok"]:
        reason = result["reason"]
        code = 409 if reason in ("cec_monitor_disabled", "cec_controller_changed") else 503
        raise HTTPException(status_code=code, detail=reason)
    return {"ok": True, "action": req.action}


@router.get("/tv/traffic")
def tv_traffic(request: Request, response: Response):
    if not api_auth.api_token_matches(request.headers.get("authorization")):
        raise HTTPException(401, "API token required", headers={"WWW-Authenticate": "Bearer"})
    response.headers["Cache-Control"] = "no-store"
    return {"frames": cec_controller.recent_traffic(player._cec_bindings())}


def _session_playing_fast() -> tuple[str, bool, bool]:
    """Cheap playing-state estimate for high-frequency UI polling."""
    sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower() or "idle"
    paused = sess == "paused"
    if bool(getattr(player, "startup_session_restore_pending", lambda: False)()):
        return sess, False, paused
    playing = sess in ("playing", "paused")
    try:
        explicit_stop_hold = float(getattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0) or 0.0) > (
            time.time() + 60.0
        )
    except Exception:
        explicit_stop_hold = False
    has_now_playing = isinstance(getattr(state, "NOW_PLAYING", None), dict)
    queue_length = len(getattr(state, "QUEUE", []) or [])
    natural_idle_hold = bool(getattr(player, "natural_idle_reset_holding", lambda: False)())
    if explicit_stop_hold and sess == "closed":
        return sess, False, False
    if (
        explicit_stop_hold
        and (not has_now_playing)
        and queue_length <= 0
        and sess in ("idle", "closed")
    ):
        return sess, False, False
    if (
        natural_idle_hold
        and (not has_now_playing)
        and queue_length <= 0
        and sess in ("idle", "closed")
    ):
        return sess, False, False
    if not playing:
        try:
            if bool(getattr(player, "playback_transitioning", lambda: False)()):
                playing = True
        except Exception:
            pass
    if not playing and isinstance(getattr(state, "NOW_PLAYING", None), dict):
        if sess not in ("idle", "closed"):
            playing = True
    return sess, playing, paused


def _derive_playback_runtime_state(
    *,
    sess: str,
    playing: bool,
    paused: bool,
    has_now_playing: bool,
    queue_length: int,
    transition_active: bool = False,
    telemetry_source: str = "none",
    telemetry_freshness: str = "unknown",
    backend_ready: bool | None = None,
) -> tuple[str, str]:
    sess_val = str(sess or "idle").strip().lower() or "idle"
    source_val = str(telemetry_source or "none").strip().lower() or "none"
    freshness_val = str(telemetry_freshness or "unknown").strip().lower() or "unknown"
    transition_reason = "queue_handoff" if int(queue_length or 0) > 0 else "play_transition"

    if sess_val == "closed":
        return "closed", "session_closed"
    if (
        backend_ready is False
        and has_now_playing
        and sess_val not in ("idle", "closed")
        and not transition_active
    ):
        return "degraded", "backend_not_ready"
    if playing:
        if paused:
            return "paused", ("runtime_paused" if source_val != "none" else "session_paused")
        if transition_active:
            return "buffering", transition_reason
        if freshness_val == "stale":
            return "degraded", "telemetry_stale"
        return "playing", ("runtime_active" if source_val != "none" else "session_active")
    if transition_active:
        return "buffering", transition_reason
    if source_val == "qt_runtime_stale" or freshness_val == "stale":
        return "degraded", "telemetry_stale"
    if has_now_playing:
        if sess_val in ("playing", "paused"):
            return "buffering", "session_runtime_gap"
        if sess_val not in ("idle", "closed"):
            return "buffering", "session_open_no_media"
    return "idle", "no_active_session"


def _playback_state_fast_snapshot() -> dict[str, object]:
    sess, playing, paused = _routes_seam("_session_playing_fast", _session_playing_fast)()
    has_now_playing = isinstance(getattr(state, "NOW_PLAYING", None), dict)
    queue_length = len(getattr(state, "QUEUE", []) or [])
    transition_active = False
    queue_handoff_transition = False
    intent_loading = False
    try:
        manual_transition = bool(getattr(player, "playback_transitioning", lambda: False)())
        queue_handoff_transition = ((sess in ("playing", "paused")) or has_now_playing) and bool(
            getattr(player, "auto_next_transitioning", lambda: False)()
        )
        intent_loading = bool(getattr(player, "playback_any_intent_loading", lambda: False)())
        transition_active = bool(manual_transition or queue_handoff_transition)
    except Exception:
        transition_active = False
        queue_handoff_transition = False
        intent_loading = False
    try:
        explicit_stop_hold = float(getattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0) or 0.0) > (
            time.time() + 60.0
        )
    except Exception:
        explicit_stop_hold = False
    natural_idle_hold = bool(getattr(player, "natural_idle_reset_holding", lambda: False)())
    closed_stop_hold = explicit_stop_hold and sess == "closed"
    natural_idle_clear_hold = (
        natural_idle_hold
        and queue_length <= 0
        and (not has_now_playing)
        and sess in ("idle", "closed")
    )
    settings_snapshot = state.get_settings()
    payload: dict[str, object] = {
        "state": sess,
        "idle_dashboard_enabled": bool(settings_snapshot.get("idle_dashboard_enabled", True)),
        "idle_notifications_enabled": bool(settings_snapshot.get("idle_notifications_enabled", True)),
        "playing": bool(playing),
        "paused": bool(paused),
        "has_now_playing": has_now_playing,
        "queue_length": queue_length,
        "playback_telemetry_source": "none",
        "playback_telemetry_freshness": "unknown",
        "position": None,
        "duration": None,
        "volume": None,
        "mute": None,
        "backend_ready": None,
        "native_qt_telemetry_selected": False,
        "native_qt_mpv_runtime_playback_active": None,
        "native_qt_mpv_runtime_stream_loaded": None,
        "native_qt_mpv_runtime_playback_started": None,
        "transitioning_between_items": transition_active,
        "transition_in_progress": transition_active,
        "dvr": None,
        "ts": int(time.time() * 1000),
    }
    try:
        qt_runtime = dict(getattr(player, "qt_shell_runtime_telemetry", lambda **_: {})() or {})
    except Exception:
        qt_runtime = {}

    field_map = (
        ("position", "mpv_runtime_time_pos"),
        ("duration", "mpv_runtime_duration"),
        ("volume", "mpv_runtime_volume"),
        ("mute", "mpv_runtime_mute"),
    )

    ipc_demuxer_cache: dict[str, object] | None = None

    def fill_from_mpv_ipc(*, force: bool = False, preserve_source: bool = False) -> bool:
        nonlocal ipc_demuxer_cache
        if not force and not (bool(payload.get("playing")) or bool(payload.get("paused"))):
            return False
        try:
            props = player.mpv_get_many(
                ["pause", "volume", "mute", "time-pos", "duration", "demuxer-cache-state"]
            )
        except Exception:
            props = {}
        if not isinstance(props, dict):
            return False
        filled = False
        fallback_map = {
            "position": "time-pos",
            "duration": "duration",
            "volume": "volume",
            "mute": "mute",
        }
        for field, key in fallback_map.items():
            value = props.get(key)
            if value is not None:
                payload[field] = value
                filled = True
        if props.get("demuxer-cache-state") is not None:
            ipc_demuxer_cache = props.get("demuxer-cache-state")
        fallback_paused = props.get("pause")
        if isinstance(fallback_paused, bool):
            payload["paused"] = fallback_paused
            filled = True
        if filled:
            if not (preserve_source and payload.get("playback_telemetry_source") == "qt_runtime"):
                payload["playback_telemetry_source"] = "mpv_ipc"
                payload["playback_telemetry_freshness"] = "unknown"
            payload["backend_ready"] = True
        return filled

    def _populate_dvr() -> None:
        if has_now_playing and (bool(payload.get("playing")) or bool(payload.get("paused"))):
            now_item = getattr(state, "NOW_PLAYING", None)
            is_live = player._item_looks_like_live_stream(now_item) or (
                isinstance(now_item, dict)
                and (
                    bool(now_item.get("is_live"))
                    or str(now_item.get("provider") or "").lower() == "iptv"
                )
            )
            if is_live:
                cache_state = (
                    qt_runtime.get("mpv_runtime_demuxer_cache_state") or ipc_demuxer_cache
                )
                payload["dvr"] = player.extract_dvr_status(
                    cache_state,
                    pos=payload.get("position"),
                    dur=payload.get("duration"),
                    is_live=True,
                )

    if not bool(qt_runtime.get("selected")):
        fill_from_mpv_ipc()
        if (
            transition_active
            and not queue_handoff_transition
            and not intent_loading
            and bool(payload.get("playing"))
            and not bool(payload.get("paused"))
            and payload.get("position") is not None
        ):
            # Once mpv IPC reports an active playback position, the sticky
            # play/seek transition window should not keep reporting buffering.
            transition_active = False
            payload["transitioning_between_items"] = False
            payload["transition_in_progress"] = False
        _populate_dvr()
        runtime_state, runtime_reason = _derive_playback_runtime_state(
            sess=sess,
            playing=bool(payload.get("playing")),
            paused=bool(payload.get("paused")),
            has_now_playing=has_now_playing,
            queue_length=queue_length,
            transition_active=transition_active,
            telemetry_source=str(payload.get("playback_telemetry_source") or "none"),
            telemetry_freshness=str(payload.get("playback_telemetry_freshness") or "unknown"),
            backend_ready=payload.get("backend_ready")
            if payload.get("backend_ready") is not None
            else None,
        )
        payload.update(state.update_playback_runtime_state(runtime_state, runtime_reason))
        return payload

    freshness = str(qt_runtime.get("freshness") or "unknown")
    source = "none"
    if bool(qt_runtime.get("available")):
        source = "qt_runtime"
    elif freshness == "stale":
        source = "qt_runtime_stale"
    if source != "none":
        payload["playback_telemetry_source"] = source
        payload["playback_telemetry_freshness"] = freshness
    payload["native_qt_telemetry_selected"] = bool(qt_runtime.get("selected"))
    payload["native_qt_mpv_runtime_playback_active"] = qt_runtime.get("mpv_runtime_playback_active")
    payload["native_qt_mpv_runtime_stream_loaded"] = qt_runtime.get("mpv_runtime_stream_loaded")
    payload["native_qt_mpv_runtime_playback_started"] = qt_runtime.get(
        "mpv_runtime_playback_started"
    )
    payload["backend_ready"] = (
        bool(qt_runtime.get("available")) if qt_runtime.get("selected") is not None else None
    )

    for field, key in field_map:
        value = qt_runtime.get(key)
        if field == "duration":
            value = player._project_plex_conversion_property("duration", value)
        elif field == "position" and value is not None:
            value = player._project_plex_conversion_property("time-pos", value)
        if value is not None:
            payload[field] = value

    runtime_paused = qt_runtime.get("mpv_runtime_paused")
    if isinstance(runtime_paused, bool):
        payload["paused"] = runtime_paused

    runtime_playing = any(
        qt_runtime.get(key) is True
        for key in (
            "mpv_runtime_playback_active",
            "mpv_runtime_stream_loaded",
            "mpv_runtime_playback_started",
        )
    )
    missing_runtime_fields = [field for field, _key in field_map if payload.get(field) is None]
    if (bool(payload.get("playing")) or runtime_playing) and bool(missing_runtime_fields):
        qt_contributed = isinstance(runtime_paused, bool) or any(
            qt_runtime.get(key) is not None for _field, key in field_map
        )
        fill_from_mpv_ipc(
            force=runtime_playing,
            preserve_source=bool(source == "qt_runtime" and qt_contributed),
        )
    if runtime_playing and not closed_stop_hold and not natural_idle_clear_hold:
        payload["playing"] = True
        payload["state"] = "paused" if bool(payload.get("paused")) else "playing"
    elif closed_stop_hold:
        transition_active = False
        payload["playing"] = False
        payload["paused"] = False
        payload["state"] = "closed"
        payload["native_qt_mpv_runtime_playback_active"] = False
        payload["native_qt_mpv_runtime_stream_loaded"] = False
        payload["native_qt_mpv_runtime_playback_started"] = False
    elif natural_idle_clear_hold:
        payload["playing"] = False
        payload["paused"] = False
        payload["state"] = "idle"
    if (
        transition_active
        and not queue_handoff_transition
        and not intent_loading
        and bool(payload.get("playing"))
        and not bool(payload.get("paused"))
        and runtime_playing
        and source == "qt_runtime"
        and qt_runtime.get("mpv_runtime_core_idle") is not True
        and (
            payload.get("position") is not None
            or qt_runtime.get("mpv_runtime_playback_started") is True
        )
    ):
        # Fresh Qt runtime telemetry confirms active playback; do not let the
        # sticky resolve/play/seek transition window keep flipping state to
        # buffering while video is actively decoding.
        transition_active = False
    transition_active = bool(transition_active)
    payload["transitioning_between_items"] = transition_active
    payload["transition_in_progress"] = transition_active
    _populate_dvr()
    runtime_state, runtime_reason = _derive_playback_runtime_state(
        sess=str(payload.get("state") or sess),
        playing=bool(payload.get("playing")),
        paused=bool(payload.get("paused")),
        has_now_playing=has_now_playing,
        queue_length=queue_length,
        transition_active=transition_active,
        telemetry_source=str(payload.get("playback_telemetry_source") or "none"),
        telemetry_freshness=str(payload.get("playback_telemetry_freshness") or "unknown"),
        backend_ready=payload.get("backend_ready")
        if payload.get("backend_ready") is not None
        else None,
    )
    payload.update(state.update_playback_runtime_state(runtime_state, runtime_reason))
    return payload


def _status_sample_intent() -> int | None:
    """Capture the playback generation before sampling session and player."""
    try:
        return int(player.current_playback_intent())
    except Exception:
        return None


def _status_payload() -> dict[str, object]:
    # Captured before any sample: reconciliation discards the sample if a
    # Close/Stop/Clear/play claimed playback while this read was in flight.
    sample_intent = _status_sample_intent()
    settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else {}
    with state.QUEUE_LOCK:
        state.ensure_queue_item_ids(state.QUEUE)
        q = list(state.QUEUE)
    sess = getattr(state, "SESSION_STATE", "idle")
    has_now_playing = isinstance(getattr(state, "NOW_PLAYING", None), dict)
    try:
        explicit_stop_hold = float(getattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0) or 0.0) > (
            time.time() + 60.0
        )
    except Exception:
        explicit_stop_hold = False
    natural_idle_hold = bool(getattr(player, "natural_idle_reset_holding", lambda: False)())
    playing = player.is_playing()
    transitioning_between_items = False
    try:
        manual_transition = bool(getattr(player, "playback_transitioning", lambda: False)())
        queue_handoff_transition = ((sess in ("playing", "paused")) or has_now_playing) and bool(
            getattr(player, "auto_next_transitioning", lambda: False)()
        )
        if (
            (not playing)
            and bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)())
            and (sess != "closed")
            and (manual_transition or queue_handoff_transition)
        ):
            # Qt startup/handoff gaps: keep UI in playing mode to avoid idle flashes.
            playing = True
            transitioning_between_items = True
    except Exception:
        transitioning_between_items = False
    if explicit_stop_hold and str(sess or "idle").strip().lower() == "closed":
        playing = False
        transitioning_between_items = False
    elif (
        explicit_stop_hold
        and (not has_now_playing)
        and (not q)
        and str(sess or "idle").strip().lower() in ("idle", "closed")
    ):
        playing = False
        transitioning_between_items = False
    elif (
        natural_idle_hold
        and (not has_now_playing)
        and (not q)
        and str(sess or "idle").strip().lower() in ("idle", "closed")
    ):
        playing = False
        transitioning_between_items = False
    runtime_caps_fn = _routes_seam("_runtime_capabilities", _runtime_capabilities)
    runtime = (
        runtime_caps_fn(playing=playing, settings_snapshot=settings_snapshot)
        if runtime_caps_fn is _runtime_capabilities else runtime_caps_fn(playing=playing)
    )
    # Treat the status assembler as the final trust boundary too. Runtime
    # adapters need the signed playback URL internally, but no adapter or test
    # double should be able to publish its credential-bearing form.
    runtime["native_qt_mpv_runtime_path"] = public_media.sanitize_public_url(
        runtime.get("native_qt_mpv_runtime_path")
    )
    effective_ytdlp_format = None
    try:
        format_fn = player._effective_ytdl_format
        if format_fn is _default_ytdl_format:
            effective_ytdlp_format = str(format_fn(settings_snapshot, profile=runtime.get("video_profile")) or "")
        else:
            effective_ytdlp_format = str(format_fn(settings_snapshot) or "")
    except Exception:
        effective_ytdlp_format = ""
    now_playing_item = getattr(state, "NOW_PLAYING", None)
    is_live_playing = bool(
        playing
        and (
            player._item_looks_like_live_stream(now_playing_item)
            or (
                isinstance(now_playing_item, dict)
                and (
                    bool(now_playing_item.get("is_live"))
                    or str(now_playing_item.get("provider") or "").lower() == "iptv"
                )
            )
        )
    )
    props: dict[str, object] = {}
    if playing:
        prop_names = ["pause", "volume", "mute", "time-pos", "duration"]
        if is_live_playing:
            prop_names.append("demuxer-cache-state")
        props = player.mpv_get_many(prop_names)
    paused = bool(props.get("pause")) if playing else False
    if playing and "pause" not in props:
        native_qt_paused = runtime.get("native_qt_mpv_runtime_paused")
        if isinstance(native_qt_paused, bool):
            paused = native_qt_paused
    # Lightweight session state (Phase 1 UX)
    sess, now_playing, playing, paused = playback_service.reconcile_status_session(
        sess=sess,
        playing=bool(playing),
        paused=bool(paused),
        explicit_stop_hold=explicit_stop_hold,
        natural_idle_hold=natural_idle_hold,
        has_queue=bool(q),
        sample_intent=sample_intent,
    )
    resume_avail = (sess == "closed") and bool(state.NOW_PLAYING)
    vol = props.get("volume") if playing else None
    mute = props.get("mute") if playing else None
    pos = props.get("time-pos") if playing else None
    dur = props.get("duration") if playing else None
    if playing and pos is None:
        native_qt_pos = runtime.get("native_qt_mpv_runtime_time_pos")
        if isinstance(native_qt_pos, (int, float)):
            pos = float(player._project_plex_conversion_property("time-pos", float(native_qt_pos)))
    if playing and dur is None:
        native_qt_dur = runtime.get("native_qt_mpv_runtime_duration")
        projected_dur = player._project_plex_conversion_property(
            "duration",
            float(native_qt_dur) if isinstance(native_qt_dur, (int, float)) else None,
        )
        if isinstance(projected_dur, (int, float)):
            dur = float(projected_dur)
    dvr = None
    if is_live_playing:
        cache_state = props.get("demuxer-cache-state")
        if cache_state is None and runtime.get("native_qt_mpv_runtime_demuxer_cache_state"):
            cache_state = runtime.get("native_qt_mpv_runtime_demuxer_cache_state")
        dvr = player.extract_dvr_status(cache_state, pos=pos, dur=dur, is_live=True)
    mdns = discovery_mdns.status()
    jf_status: dict[str, object] = {}
    try:
        jf_status = jellyfin_receiver.status() or {}
    except Exception:
        jf_status = {}
    jf_enabled = bool(jf_status.get("enabled"))
    jf_running = bool(jf_status.get("running"))
    jf_connected = bool(jf_status.get("connected"))
    jf_authenticated = bool(jf_status.get("authenticated"))
    jf_control_auth_source = str(jf_status.get("control_auth_source") or "none")
    jf_cast_target_scope = str(jf_status.get("cast_target_scope") or "unavailable")
    jf_cast_target_ready = bool(jf_status.get("cast_target_ready"))
    jf_catalog_auth_source = str(jf_status.get("catalog_auth_source") or "none")
    jf_catalog_ready = bool(jf_status.get("catalog_ready"))
    jf_sync_health = str(jf_status.get("sync_health") or "")
    jf_sync_health_reason = str(jf_status.get("sync_health_reason") or "")
    jf_last_sync_age_sec = jf_status.get("last_sync_age_sec")
    jf_stopped_suppressed_count = int(jf_status.get("stopped_suppressed_count") or 0)
    jf_stopped_dedupe_enabled = bool(jf_status.get("stopped_dedupe_enabled"))
    jf_stopped_dedupe_window_sec = jf_status.get("stopped_dedupe_window_sec")
    jf_complete_ratio = jf_status.get("complete_ratio")
    jf_complete_remaining_sec = jf_status.get("complete_remaining_sec")
    jf_catalog_user_id = str(jf_status.get("catalog_user_id") or "")
    jf_catalog_user_source = str(jf_status.get("catalog_user_source") or "none")
    jf_catalog_user_id_rejected = str(jf_status.get("catalog_user_id_rejected") or "")
    jf_catalog_cache_entries = int(jf_status.get("catalog_cache_entries") or 0)
    jf_catalog_cache_max_entries = int(jf_status.get("catalog_cache_max_entries") or 0)
    jf_catalog_cache_clears = int(jf_status.get("catalog_cache_clears") or 0)
    jf_catalog_cache_last_cleared_ts = jf_status.get("catalog_cache_last_cleared_ts")
    jf_last_error = str(jf_status.get("last_error") or "")
    jf_server_type = (
        str(
            jf_status.get("server_type")
            or settings_snapshot.get("jellyfin_server_type")
            or "jellyfin"
        )
        .strip()
        .lower()
    )
    if jf_server_type not in ("jellyfin", "emby"):
        jf_server_type = "jellyfin"
    jf_server_url_configured = bool(
        str(jf_status.get("server_url") or "").strip()
        or str(settings_snapshot.get("jellyfin_server_url") or "").strip()
    )
    playback_telemetry_source = "none"
    playback_telemetry_freshness = "unknown"
    native_qt_runtime_mode = bool(
        runtime.get("player_backend") == "qt"
        and str(runtime.get("qt_runtime_mode_effective") or "") != "external_mpv"
    )
    if playing:
        native_qt_source = str(runtime.get("native_qt_telemetry_source") or "")
        if native_qt_source and native_qt_source != "none":
            playback_telemetry_source = native_qt_source
            playback_telemetry_freshness = str(
                runtime.get("native_qt_telemetry_freshness") or "unknown"
            )
        elif (not native_qt_runtime_mode) and bool(runtime.get("ipc_socket_exists")):
            playback_telemetry_source = "mpv_ipc"
            playback_telemetry_freshness = "unknown"
    include_mpv_log_tail = str(
        os.getenv("RELAYTV_STATUS_INCLUDE_MPV_LOG", "0") or ""
    ).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    runtime_state_info = state.update_playback_runtime_state(
        *_derive_playback_runtime_state(
            sess=str(sess or "idle"),
            playing=bool(playing),
            paused=bool(paused),
            has_now_playing=isinstance(now_playing, dict),
            queue_length=len(q),
            transition_active=bool(transitioning_between_items),
            telemetry_source=playback_telemetry_source,
            telemetry_freshness=playback_telemetry_freshness,
            backend_ready=runtime.get("backend_ready") if isinstance(runtime, dict) else None,
        )
    )
    annotated_now_playing = _annotate_upload_item(now_playing)
    annotated_queue = _annotate_queue_items(q)
    iptv_status: dict[str, object] = {"enabled": iptv_service.enabled()}
    if iptv_status["enabled"]:
        try:
            iptv_status = iptv_service.status()
        except Exception:
            iptv_status.update({"source_count": 0, "channel_count": 0})
    browse_st: dict[str, object] = {}
    try:
        browse_st = browse_service.status_summary()
    except Exception:
        browse_st = {}
    # Durable-write health. A device whose disk stopped accepting writes used
    # to look completely healthy while quietly discarding every setting and
    # queue change; the key is absent while writes are landing, so the payload
    # only grows when something is actually wrong.
    persistence = (
        state.persistence_health() if hasattr(state, "persistence_health") else {"ok": True}
    )

    payload: dict[str, object] = {
        "state": sess,
        "device_name": str(settings_snapshot.get("device_name") or "RelayTV"),
        "idle_dashboard_enabled": bool(settings_snapshot.get("idle_dashboard_enabled", True)),
        "idle_notifications_enabled": bool(
            settings_snapshot.get("idle_notifications_enabled", True)
        ),
        "mdns_advertising": bool(mdns.get("active")),
        "mdns_service_type": str(mdns.get("service_type") or ""),
        "iptv_enabled": bool(iptv_status.get("enabled")),
        "iptv_source_count": int(iptv_status.get("source_count") or 0),
        "iptv_channel_count": int(iptv_status.get("channel_count") or 0),
        "browse_enabled": bool(browse_st.get("enabled")),
        "browse_connected": bool(browse_st.get("connected")),
        "browse_server_count": len(browse_st.get("servers") or []),
        "browse_connected_count": sum(
            1
            for server in (browse_st.get("servers") or [])
            if server.get("enabled") and server.get("connected")
        ),
        "browse_best_latency_ms": browse_st.get("best_latency_ms"),
        "jellyfin_enabled": jf_enabled,
        "jellyfin_running": jf_running,
        "jellyfin_connected": jf_connected,
        "jellyfin_authenticated": jf_authenticated,
        "jellyfin_control_auth_source": jf_control_auth_source,
        "jellyfin_cast_target_scope": jf_cast_target_scope,
        "jellyfin_cast_target_ready": jf_cast_target_ready,
        "jellyfin_catalog_auth_source": jf_catalog_auth_source,
        "jellyfin_catalog_ready": jf_catalog_ready,
        "jellyfin_sync_health": jf_sync_health,
        "jellyfin_sync_health_reason": jf_sync_health_reason,
        "jellyfin_last_sync_age_sec": jf_last_sync_age_sec,
        "jellyfin_stopped_suppressed_count": jf_stopped_suppressed_count,
        "jellyfin_stopped_dedupe_enabled": jf_stopped_dedupe_enabled,
        "jellyfin_stopped_dedupe_window_sec": jf_stopped_dedupe_window_sec,
        "jellyfin_complete_ratio": jf_complete_ratio,
        "jellyfin_complete_remaining_sec": jf_complete_remaining_sec,
        "jellyfin_catalog_user_id": jf_catalog_user_id,
        "jellyfin_catalog_user_source": jf_catalog_user_source,
        "jellyfin_catalog_user_id_rejected": jf_catalog_user_id_rejected,
        "jellyfin_catalog_cache_entries": jf_catalog_cache_entries,
        "jellyfin_catalog_cache_max_entries": jf_catalog_cache_max_entries,
        "jellyfin_catalog_cache_clears": jf_catalog_cache_clears,
        "jellyfin_catalog_cache_last_cleared_ts": jf_catalog_cache_last_cleared_ts,
        "jellyfin_last_error": jf_last_error,
        "jellyfin_server_type": jf_server_type,
        "jellyfin_server_url_configured": jf_server_url_configured,
        "jellyfin_playback_mode": jellyfin_service.effective_playback_mode(settings_snapshot),
        "pause_reason": state.get_pause_reason() if hasattr(state, "get_pause_reason") else None,
        "resume_available": resume_avail,
        # Same authoritative signal the fast snapshot carries; without it the
        # client's fast/full views can disagree at idle and flap the UI.
        "has_now_playing": isinstance(now_playing, dict),
        "playing": playing,
        "paused": paused,
        "playback_telemetry_source": playback_telemetry_source,
        "playback_telemetry_freshness": playback_telemetry_freshness,
        "volume": vol,
        "mute": mute,
        "position": pos,
        "duration": dur,
        "dvr": dvr,
        "now_playing": annotated_now_playing,
        "queue": annotated_queue,
        "queue_length": len(q),
        "transitioning_between_items": transitioning_between_items,
        "transition_in_progress": bool(transitioning_between_items),
        "last_transition_reason": str(
            runtime_state_info.get("playback_runtime_state_reason") or ""
        ),
        "mpv_log_tail": player.get_mpv_log_tail(40) if include_mpv_log_tail else [],
        **runtime,
        **runtime_state_info,
        "effective_ytdlp_format": effective_ytdlp_format,
    }
    if not persistence.get("ok", True):
        payload["persistence"] = persistence
    return payload


@router.get("/status")
def status():
    return _routes_seam("_status_payload", _status_payload)()
