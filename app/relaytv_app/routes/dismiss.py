# SPDX-License-Identifier: GPL-3.0-only
"""Serialize display dismissal with dashboard settings and resumable close."""

from fastapi import APIRouter, HTTPException

from .. import drm_qt, player, state
from ..settings_registry import sync_runtime_config_from_settings
from .playback import _close_with_notifications
from .settings import _sync_idle_visual_surfaces_after_settings, ordered_settings_effects

router = APIRouter()


@router.post("/x11/overlay/dismiss")
def x11_overlay_dismiss():
    keys = {"idle_dashboard_enabled"}
    with ordered_settings_effects(keys):
        intent = player.current_playback_intent()
        try:
            updated = state.update_settings({"idle_dashboard_enabled": False})
        except Exception as exc:
            raise HTTPException(status_code=500, detail="Could not save dashboard setting") from exc
        sync_runtime_config_from_settings(updated, keys=keys)

        with state.SESSION_LOCK:
            session = state.SESSION_STATE
            retained = state.NOW_PLAYING if session == "closed" else None
        active = (
            session in ("playing", "paused")
            or player.playback_any_intent_active()
            or player.playback_any_intent_loading()
            or (session != "closed" and player.is_playing())
        )
        if active:
            kms = drm_qt.enabled()
            result = _close_with_notifications(
                idle_surface_enabled=kms, keep_shell_allowed=kms, expected_intent=intent,
            )
            closed = result["closed_playback"]
            resume = result["preserve_resume"]
            position = result["position"]
            superseded = result["superseded"]
        else:
            _sync_idle_visual_surfaces_after_settings()
            closed = superseded = False
            resume = isinstance(retained, dict)
            position = retained.get("resume_pos") if resume else None

        return {
            "ok": True,
            "idle_dashboard_enabled": False,
            "closed_playback": closed,
            "resume_available": resume,
            "position": position,
            "status": "superseded" if superseded else ("closed" if resume else "idle"),
        }
