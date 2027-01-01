# SPDX-License-Identifier: GPL-3.0-only
"""Provider-aware playback tracks. Reading the dock never starts discovery."""

from __future__ import annotations

from concurrent.futures import Future
import threading

from fastapi import HTTPException

from . import playback_service, player, state
from .integrations import jellyfin_receiver, jellyfin_service as jellyfin
from .track_normalization import normalize_tracks, subtitle_state, track_id as parse_id


def _catalog(now: dict) -> bool:
    return bool(now.get("jellyfin_item_id")) or now.get("provider") in {"jellyfin", "emby"}


def _plex_conversion(now: dict) -> bool:
    return now.get("provider") == "plex" and now.get("plex_stream_mode") in {"remux", "transcode"}


def _source_selection(now: dict, kind: str, tracks: list, selected: object) -> int | None:
    stored = now.get(f"jellyfin_{kind}_stream_index")
    if not jellyfin.server_selects_tracks(now):
        for row in tracks:
            if not isinstance(row, dict):
                continue
            if kind == "audio" and row.get("type") != "audio":
                continue
            if kind == "subtitle" and not jellyfin.track_type_is_subtitle(row.get("type")):
                continue
            active_id = parse_id(selected)
            if (active_id is not None and active_id == parse_id(row.get("id"))) or (
                selected is None and row.get("selected")
            ):
                # External files have their own demuxer, usually starting at
                # ff-index zero. Only the catalog knows their source index.
                if kind == "subtitle" and row.get("external"):
                    if stored is None or stored == "":
                        index, _ = jellyfin._match_runtime_selected_stream(
                            now.get("subtitle_streams") or [],
                            [dict(row, selected=True)],
                            kind="subtitle",
                        )
                        if index is not None:
                            return index
                    break
                index = parse_id(row.get("ff-index"), catalog=True)
                source = parse_id(row.get("src-id"))
                if index is not None:
                    return index
                if source is not None:
                    return source - 1
    if stored is None or stored == "":
        extract = (
            jellyfin.extract_audio_stream_index_from_url
            if kind == "audio"
            else jellyfin.extract_subtitle_stream_index_from_url
        )
        stored = extract(str(now.get("url") or ""))
    if kind == "subtitle" and str(stored) == "-1":
        return -1
    return parse_id(stored, catalog=True)


def _needs_discovery(now: dict) -> bool:
    return _catalog(now) and any(
        not isinstance(now.get(key), list) for key in ("audio_streams", "subtitle_streams")
    )


def cached_track_snapshot(now: dict | None, runtime_snapshot: dict) -> dict:
    """Build allowlisted rows solely from supplied session and heartbeat data."""
    now = now or {}
    catalog = _catalog(now)
    tracks = runtime_snapshot.get("mpv_runtime_track_list")
    if not isinstance(tracks, list) or _plex_conversion(now):
        tracks = []
    audio = normalize_tracks(
        now.get("audio_streams") if catalog else tracks, kind="audio", catalog=catalog
    )
    subtitles = normalize_tracks(
        now.get("subtitle_streams") if catalog else tracks, kind="subtitle", catalog=catalog
    )
    aid = runtime_snapshot.get("mpv_runtime_aid")
    sid = runtime_snapshot.get("mpv_runtime_sid")
    sub_state = subtitle_state(sid, runtime_snapshot.get("mpv_runtime_sub_visibility"))
    if catalog:
        aid = _source_selection(now, "audio", tracks, aid)
        sid = _source_selection(now, "subtitle", tracks, sid)
        if jellyfin.server_selects_tracks(now):
            sub_state = "unknown" if sid is None else "off" if sid == -1 else "active"
    else:
        aid, sid = parse_id(aid), parse_id(sid)
        if _plex_conversion(now):
            sub_state = "unknown"
    for row in audio:
        if catalog or aid is not None:
            row["selected"] = row["id"] == aid
    for row in subtitles:
        row["selected"] = sub_state == "active" and row["id"] == sid
    off = {
        "id": None,
        "type": "subtitle",
        "label": "Off",
        "is_off": True,
        "selected": sub_state == "off",
    }
    return {
        "audio_tracks": audio,
        "subtitle_tracks": [off, *subtitles] if subtitles else [],
        "audio_count": len(audio),
        "subtitle_count": len(subtitles),
        "subtitle_state": sub_state,
        "needs_discovery": _needs_discovery(now),
    }


_discovery_lock = threading.Lock()
_discoveries: dict[str, Future] = {}
_DISCOVERY_TIMEOUT = 5.0


def _discover(now: dict, generation: str, future: Future) -> None:
    try:
        detail = jellyfin.track_detail(now)
        metadata = {
            key: detail[key]
            for key in ("audio_streams", "subtitle_streams")
            if isinstance(detail.get(key), list)
        }
        intent = player.current_playback_intent()
        playback_service.require_generation(generation)

        def publish():
            # apply_playback_intent owns the non-reentrant intent lock here.
            runtime = player._qt_shell_runtime_snapshot() or {}
            with state.SESSION_LOCK:
                current = state.NOW_PLAYING
                if not current or generation != playback_service.sample_generation(
                    intent, current, state.SESSION_STATE, runtime,
                ):
                    raise HTTPException(409, "superseded")
                playback_service.update_now_playing({**current, **metadata}, persist=False)

        if not player.apply_playback_intent(intent, publish):
            raise HTTPException(409, "superseded")
        future.set_result(metadata)
    except HTTPException as exc:
        future.set_exception(exc)
    except Exception:
        future.set_exception(HTTPException(502, "Track discovery failed"))
    finally:
        with _discovery_lock:
            _discoveries.pop(generation, None)


def discover_tracks_coalesced(now: dict, *, expected_generation: str | None = None) -> dict:
    """Return the display snapshot. Bound both caller wait and outstanding lookups."""
    generation = expected_generation or playback_service.playback_generation()
    playback_service.require_generation(generation)
    if not _needs_discovery(now):
        return cached_track_snapshot(now, player._qt_shell_runtime_snapshot() or {})
    with _discovery_lock:
        current = state.NOW_PLAYING or {}
        if playback_service.session_identity(current) != playback_service.session_identity(now):
            raise HTTPException(409, "superseded")
        future = _discoveries.get(generation)
        if future is None and _needs_discovery(current):
            if len(_discoveries) >= 4:
                raise HTTPException(503, "Track discovery busy")
            future = _discoveries[generation] = Future()
            try:
                threading.Thread(
                    target=_discover, args=(dict(now), generation, future), daemon=True
                ).start()
            except RuntimeError:
                _discoveries.pop(generation, None)
                raise HTTPException(503, "Track discovery unavailable") from None
    if future is not None:
        try:
            future.result(timeout=_DISCOVERY_TIMEOUT)
        except TimeoutError:
            playback_service.require_generation(generation)
            raise HTTPException(504, "Track discovery timed out") from None
        except HTTPException:
            playback_service.require_generation(generation)
            raise
    playback_service.require_generation(generation)
    return cached_track_snapshot(state.NOW_PLAYING, player._qt_shell_runtime_snapshot() or {})


def _select(
    kind: str,
    track_id: object,
    off: bool,
    expected_generation: str | None,
    persist_preference: bool,
) -> dict:
    generation = (
        playback_service.playback_generation()
        if expected_generation is None
        else expected_generation
    )
    playback_service.require_generation(generation)
    now = state.NOW_PLAYING or {}
    if not now or _plex_conversion(now) or state.SESSION_STATE in {"idle", "closed"}:
        raise HTTPException(409, "Track selection unavailable")
    tid = parse_id(track_id, catalog=_catalog(now))
    if not off and tid is None:
        raise HTTPException(422, "Invalid track ID")
    if _catalog(now):
        switch = jellyfin.switch_audio_track if kind == "audio" else jellyfin.switch_subtitle_track
        status = {} if jellyfin._is_custom_jellyfin_item(now) else jellyfin_receiver.status()
        result = switch(
            -1 if off else tid,
            server_status=status,
            expected_generation=generation,
            persist_preference=persist_preference,
        )
        return {"ok": True, "method": result.get("method", "restart")}
    if not off:
        props = player.mpv_get_many(["track-list"], fresh=True)
        playback_service.require_generation(generation)
        rows = normalize_tracks(props.get("track-list"), kind=kind)
        if not any(row["id"] == tid for row in rows):
            raise HTTPException(409, "Track unavailable")

    playback_service.require_generation(generation)
    with player.control_dispatch(generation):
        if off:
            player.disable_live_subtitle_track()
        elif kind == "subtitle":
            player.enable_live_subtitle_track(tid)
        else:
            player.mpv_set("aid", tid)
    playback_service.require_generation(generation)
    return {"ok": True, "method": "mpv_runtime_sid" if kind == "subtitle" else "mpv_runtime_aid"}


def select_audio_track(track_id, *, expected_generation=None, persist_preference=False) -> dict:
    return _select("audio", track_id, False, expected_generation, persist_preference)


def select_subtitle_track(
    track_id, *, off=False, expected_generation=None, persist_preference=False
) -> dict:
    return _select("subtitle", track_id, off, expected_generation, persist_preference)
