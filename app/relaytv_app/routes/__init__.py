# SPDX-License-Identifier: GPL-3.0-only
"""Aggregate RelayTV HTTP/WebSocket router and legacy compatibility re-exports."""

import os as os
import threading as threading
import time as time

from fastapi import APIRouter, HTTPException as HTTPException

from .. import (
    api_auth as api_auth, config as config, discovery_mdns as discovery_mdns, i18n as i18n,
    playback_service as playback_service, player as player, public_media as public_media,
    resolver as resolver, state as state, upload_store as upload_store,
    video_profile as video_profile, x11_overlay as x11_overlay,
)
from ..integrations import jellyfin_receiver as jellyfin_receiver, jellyfin_service as jellyfin_service
from ._shared import (
    _annotate_queue_items as _annotate_queue_items,
    _annotate_upload_item as _annotate_upload_item,
    _annotate_upload_items as _annotate_upload_items,
    _best_connect_url as _best_connect_url,
    _can_preserve_closed_session as _can_preserve_closed_session,
    _canonical_jellyfin_item_id as _canonical_jellyfin_item_id,
    _canonical_jellyfin_url_key as _canonical_jellyfin_url_key,
    _capture_current_playback_state as _capture_current_playback_state,
    _complete_temporary_playback as _complete_temporary_playback,
    _control_ack_payload as _control_ack_payload,
    _control_result_or_raise as _control_result_or_raise,
    _discard_interrupted_playback_state as _discard_interrupted_playback_state,
    _discard_temporary_playback as _discard_temporary_playback,
    _env_choice as _env_choice, _env_flag as _env_flag, _escape_html_attr as _escape_html_attr,
    _first_nonempty_str as _first_nonempty_str, _host_urls as _host_urls,
    _inline_script_json as _inline_script_json,
    _jellyfin_emit_stopped_hint as _jellyfin_emit_stopped_hint,
    _public_host_urls as _public_host_urls,
    _qt_runtime_seek_via_time_pos as _qt_runtime_seek_via_time_pos,
    _restore_playback_state as _restore_playback_state,
    _resume_paused_current_session_in_place as _resume_paused_current_session_in_place,
    _seek_absolute_result as _seek_absolute_result,
    _seek_live_cache_result as _seek_live_cache_result,
    _seek_relative_result as _seek_relative_result,
    _seek_to_live_result as _seek_to_live_result,
    _seek_transition_hold_sec as _seek_transition_hold_sec,
    _smart_item_from_url as _smart_item_from_url,
    _temporary_watchdog as _temporary_watchdog,
    _tv_i18n_bootstrap as _tv_i18n_bootstrap, _tv_locale_settings as _tv_locale_settings,
    logger as logger,
)
from .app_info import router as app_info_router
from .assets import _resolve_static_asset as _resolve_static_asset, router as assets_router
from .browse import router as browse_router
from .capabilities import (
    _display_session_available as _display_session_available,
    _headless_runtime as _headless_runtime, _host_session_type as _host_session_type,
    _idle_dashboard_enabled_for_player as _idle_dashboard_enabled_for_player,
    _idle_notifications_enabled_for_player as _idle_notifications_enabled_for_player,
    _idle_visual_surface_enabled_for_player as _idle_visual_surface_enabled_for_player,
    _notification_capabilities as _notification_capabilities,
    _overlay_prefers_native_qt_toast as _overlay_prefers_native_qt_toast,
    _qt_shell_runtime_running as _qt_shell_runtime_running,
    _runtime_capabilities as _runtime_capabilities,
    _x11_mode_notifications as _x11_mode_notifications,
    notifications_capabilities as notifications_capabilities, router as capabilities_router,
    runtime_capabilities as runtime_capabilities,
)
from .devices import router as devices_router
from .dismiss import router as dismiss_router, x11_overlay_dismiss as x11_overlay_dismiss
from .health import router as health_router
from .idle import (
    _idle_html as _idle_html, _idle_panel_catalog as _idle_panel_catalog,
    _idle_weather_proxy_url as _idle_weather_proxy_url,
    _render_connect_qr_svg as _render_connect_qr_svg, get_idle_weather as get_idle_weather,
    idle_page as idle_page, qr_connect_svg as qr_connect_svg, router as idle_router,
)
from .iptv import router as iptv_router
from .jellyfin import (
    JellyfinAudioSelectReq as JellyfinAudioSelectReq, JellyfinCommandReq as JellyfinCommandReq,
    JellyfinConnectReq as JellyfinConnectReq, JellyfinItemActionReq as JellyfinItemActionReq,
    JellyfinSubtitleSelectReq as JellyfinSubtitleSelectReq,
    _require_jellyfin_catalog_ready as _require_jellyfin_catalog_ready,
    jellyfin_audio_options as jellyfin_audio_options,
    jellyfin_audio_select as jellyfin_audio_select,
    jellyfin_catalog_cache_clear as jellyfin_catalog_cache_clear, jellyfin_home as jellyfin_home,
    jellyfin_integration_command as jellyfin_integration_command,
    jellyfin_integration_connect as jellyfin_integration_connect,
    jellyfin_integration_disconnect as jellyfin_integration_disconnect,
    jellyfin_integration_heartbeat as jellyfin_integration_heartbeat,
    jellyfin_integration_progress_snapshot as jellyfin_integration_progress_snapshot,
    jellyfin_integration_push as jellyfin_integration_push,
    jellyfin_integration_register as jellyfin_integration_register,
    jellyfin_integration_status as jellyfin_integration_status,
    jellyfin_integration_stopped as jellyfin_integration_stopped,
    jellyfin_integration_stopped_snapshot as jellyfin_integration_stopped_snapshot,
    jellyfin_item_action as jellyfin_item_action, jellyfin_item_adjacent as jellyfin_item_adjacent,
    jellyfin_item_detail as jellyfin_item_detail, jellyfin_movies as jellyfin_movies,
    jellyfin_search as jellyfin_search, jellyfin_subtitle_options as jellyfin_subtitle_options,
    jellyfin_subtitle_select as jellyfin_subtitle_select, jellyfin_tv_series as jellyfin_tv_series,
    jellyfin_tv_series_episodes as jellyfin_tv_series_episodes,
    jellyfin_tv_series_play_all as jellyfin_tv_series_play_all,
    jellyfin_tv_series_seasons as jellyfin_tv_series_seasons, router as jellyfin_router,
)
from .overlay import (
    OverlayClientStateReq as OverlayClientStateReq, OverlayReq as OverlayReq,
    _ensure_idle_dashboard_surface as _ensure_idle_dashboard_surface,
    _ensure_notification_surface as _ensure_notification_surface,
    _native_qt_toast_image_url as _native_qt_toast_image_url,
    _overlay_allow_images as _overlay_allow_images,
    _playback_notification_display_sec as _playback_notification_display_sec,
    _playback_notification_fade_ms as _playback_notification_fade_ms,
    _push_overlay_toast as _push_overlay_toast,
    _push_queue_added_toast as _push_queue_added_toast,
    _push_queue_added_toast_async as _push_queue_added_toast_async,
    _queue_toast_allows_lightweight_payload as _queue_toast_allows_lightweight_payload,
    _queue_toast_metadata_ready as _queue_toast_metadata_ready,
    _queue_toast_metadata_wait_sec as _queue_toast_metadata_wait_sec,
    _queue_toast_payload as _queue_toast_payload,
    _sync_idle_visual_surfaces_after_settings as _sync_idle_visual_surfaces_after_settings,
    notify as notify, overlay as overlay, router as overlay_router, toast as toast,
    x11_host_urls as x11_host_urls, x11_overlay_client_state as x11_overlay_client_state,
    x11_overlay_events as x11_overlay_events, x11_overlay_page as x11_overlay_page,
)
from .peers import (
    PeerCreateReq as PeerCreateReq, PeerPatchReq as PeerPatchReq, PeerSendReq as PeerSendReq,
    peers_add as peers_add, peers_identity as peers_identity, peers_list as peers_list,
    peers_probe as peers_probe, peers_probe_saved as peers_probe_saved,
    peers_remove as peers_remove, peers_send as peers_send, peers_update as peers_update,
    router as peers_router,
)
from .playback import (
    MuteReq as MuteReq, PlayAtReq as PlayAtReq, PlayNowReq as PlayNowReq, PlayReq as PlayReq,
    PlayTemporaryReq as PlayTemporaryReq, SeekAbsReq as SeekAbsReq, SeekReq as SeekReq,
    ShareReq as ShareReq, VolumeReq as VolumeReq, _play_now_item as _play_now_item,
    _preserve_current_to_queue_front as _preserve_current_to_queue_front,
    clear_now_playing as clear_now_playing, clear_resumable_session as clear_resumable_session,
    close as close, mute as mute, next_track as next_track, pause as pause, play as play,
    play_at as play_at, play_now as play_now, play_temporary as play_temporary,
    play_temporary_cancel as play_temporary_cancel, playback_live as playback_live,
    playback_play as playback_play, playback_state as playback_state,
    playback_toggle as playback_toggle, previous as previous, resume as resume,
    resume_session as resume_session, router as playback_router, seek as seek,
    seek_abs as seek_abs, share as share, share_target as share_target, smart as smart,
    stop as stop, toggle_pause as toggle_pause, volume as volume,
)
from .playback_controls import router as playback_controls_router
from .plex import router as plex_router
from .postlive import router as postlive_router
from .queue import router as queue_router
from .realtime import (
    _ui_event_push as _ui_event_push, _ui_event_push_queue as _ui_event_push_queue,
    _ui_events_sse as _ui_events_sse, _ui_snapshot_sampler as _ui_snapshot_sampler,
    _ui_websocket_session as _ui_websocket_session, _x11_overlay_push as _x11_overlay_push,
    _x11_overlay_sse as _x11_overlay_sse,
    _x11_overlay_websocket_session as _x11_overlay_websocket_session, router as realtime_router,
    start_realtime_runtime as start_realtime_runtime,
    stop_realtime_runtime as stop_realtime_runtime, ui_events as ui_events,
    ui_websocket as ui_websocket, x11_overlay_websocket as x11_overlay_websocket,
)
from .seerr import router as seerr_router
from .settings import (
    SettingsReq as SettingsReq, YouTubeCookiesUploadReq as YouTubeCookiesUploadReq,
    clear_youtube_cookies as clear_youtube_cookies, get_settings as get_settings,
    router as settings_router, update_settings as update_settings,
    upload_youtube_cookies as upload_youtube_cookies,
)
from .snapshots import router as snapshots_router
from .status import (
    _derive_playback_runtime_state as _derive_playback_runtime_state,
    _playback_state_fast_snapshot as _playback_state_fast_snapshot,
    _session_playing_fast as _session_playing_fast, _status_payload as _status_payload,
    discovery_status as discovery_status, router as status_router, status as status,
    tv_status as tv_status,
)
from .ui import _ui_asset_version as _ui_asset_version, root as root, router as ui_router, ui as ui
from .uploads import (
    ingest_media as ingest_media, ingest_media_enqueue as ingest_media_enqueue,
    ingest_media_play as ingest_media_play, router as uploads_router,
)
from .youtube_stream import router as youtube_stream_router

router = APIRouter()
for _subrouter in (
    app_info_router, assets_router, browse_router, capabilities_router, devices_router, dismiss_router,
    health_router, idle_router, iptv_router, jellyfin_router, overlay_router, peers_router,
    playback_router, playback_controls_router, plex_router, postlive_router, queue_router,
    realtime_router, seerr_router,
    settings_router, snapshots_router, status_router, ui_router, uploads_router,
    youtube_stream_router,
):
    router.include_router(_subrouter)

_TEMP_PLAYBACK_LOCK = playback_service._TEMP_PLAYBACK_LOCK
_TEMP_PLAYBACK_STACK = playback_service._TEMP_PLAYBACK_STACK

_extract_jellyfin_audio_stream_index_from_url = jellyfin_service.extract_audio_stream_index_from_url
_extract_jellyfin_subtitle_stream_index_from_url = (
    jellyfin_service.extract_subtitle_stream_index_from_url
)
_extract_jellyfin_item_id_from_url_raw = jellyfin_service.extract_item_id_from_url_raw
_jellyfin_runtime_selected_audio_stream = jellyfin_service.runtime_selected_audio_stream
_jellyfin_runtime_selected_subtitle_stream = jellyfin_service.runtime_selected_subtitle_stream
_jellyfin_emit_progress_hint = jellyfin_service.emit_progress_hint
_jellyfin_stopped_snapshot = jellyfin_service.stopped_snapshot
_jellyfin_progress_snapshot = jellyfin_service.progress_snapshot
_reset_jellyfin_command_state = jellyfin_service.reset_command_state
_jellyfin_should_suppress_duplicate_ui_action = jellyfin_service.should_suppress_duplicate_ui_action


def _ui_event_push_jellyfin(
    action: str,
    *,
    refresh_active_tab: bool = False,
    refresh_settings: bool = False,
    refresh_status: bool = True,
    reason: str = "",
) -> None:
    _ui_event_push(
        "jellyfin",
        {
            "type": "jellyfin",
            "action": str(action or "").strip() or "refresh",
            "reason": str(reason or "").strip(),
            "refresh_active_tab": bool(refresh_active_tab),
            "refresh_settings": bool(refresh_settings),
            "refresh_status": bool(refresh_status),
            "ts": time.time(),
        },
    )


def _jellyfin_integration_command_impl(req: JellyfinCommandReq, *, guard=None, **kwargs):
    """Normalized Jellyfin command ingress forwarding route-side control and UI seams."""
    return jellyfin_service.handle_command(
        req,
        guard=guard,
        controls={
            "stop": lambda: stop(),
            "pause": lambda: pause(),
            "resume": lambda: resume(),
            "seek": lambda sec: seek_abs(SeekAbsReq(sec=float(sec))),
            "seek_relative": lambda delta: _seek_relative_result(float(delta)),
            "next": lambda: next_track(),
            "previous": lambda: previous(),
            "set_volume": lambda vol: volume(VolumeReq(set=vol)),
            "mute": lambda muted: mute(MuteReq(set=muted)),
        },
        ui={
            "toast": lambda **kw: _push_overlay_toast(**kw),
            "notification_display_sec": lambda: _playback_notification_display_sec(),
            "queue_event": lambda event, **kw: _ui_event_push_queue(event, **kw),
            "jellyfin_event": lambda event, **kw: _ui_event_push_jellyfin(event, **kw),
        },
        **kwargs,
    )
