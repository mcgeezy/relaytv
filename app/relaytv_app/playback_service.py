# SPDX-License-Identifier: GPL-3.0-only
"""Playback transition service (docs/ARCHITECTURE.md).

Explicit command vocabulary for playback transitions (architecture review
Finding 4). Facade-first: each command delegates 1:1 to the current
implementation so behavior is provably unchanged; later milestones move the
policy itself behind these commands (M3 auto-next suppression, M4 temporary
playback stack, M5 close/resume semantics, M6 queue advancement policy).

Review command mapping:

- ``play_now``          -> ``player.play_item`` (play / play-now / smart /
                           share / resume start paths)
- ``queue_item``        -> queue append + persist + prefetch/prime
- ``advance_queue``     -> ``player.advance_queue_playback``
- ``stop_all``          -> ``player.stop_mpv``
- ``stop_keep_shell``   -> ``player.stop_playback_keep_qt_shell``
- ``suppress_auto_next`` / ``clear_auto_next_suppression`` -> the
  ``state.AUTO_NEXT_SUPPRESS_UNTIL`` write API (all writers migrate in M3)
- ``close_current``, ``resume_session``, ``natural_end`` arrive with M5/M6
  when their implementations move out of the routes package and player.

The Phase 3 end state is that this module is the only writer of the playback
transition globals outside ``state.py`` (see
docs/TRANSITION_INVENTORY.md). Delegation goes through
module attributes (``player.play_item``) on purpose: tests monkeypatch those
attributes and must keep intercepting the calls.
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException

from . import media_identity, player, public_media, resolver, state
from .cec_events import CecEvent
from .cec_remote import Press as RemotePress
from .config import env_float
from .debug import get_logger

logger = get_logger("playback")

# The queue-advance outcome vocabulary routes catch; defined by the player's
# advance mechanics, re-exported so callers need only the service.
QueueAdvanceEmptyError = player.QueueAdvanceEmptyError
QueueAdvanceSuppressedError = player.QueueAdvanceSuppressedError

_QUEUE_IMPORT_GENERATION = 0
_QUEUE_IMPORT_LOCAL = threading.local()


class QueueImportCancelled(HTTPException):
    def __init__(self, detail: str = "Series import cancelled by queue Clear"):
        super().__init__(409, detail)


@contextmanager
def queue_import():
    """Bind this synchronous batch to Clear and to the play that owns its tail."""
    previous = getattr(_QUEUE_IMPORT_LOCAL, "generation", None)
    previous_intent = getattr(_QUEUE_IMPORT_LOCAL, "intent", None)
    with state.QUEUE_LOCK:
        generation = _QUEUE_IMPORT_GENERATION
    _QUEUE_IMPORT_LOCAL.generation = generation
    _QUEUE_IMPORT_LOCAL.intent = player.current_playback_intent()
    try:
        yield
    finally:
        _QUEUE_IMPORT_LOCAL.generation = previous
        _QUEUE_IMPORT_LOCAL.intent = previous_intent


@contextmanager
def queue_commit():
    """Serialize a queue mutation with Clear and reject retired batch work."""
    with state.QUEUE_LOCK:
        generation = getattr(_QUEUE_IMPORT_LOCAL, "generation", None)
        if generation is not None and generation != _QUEUE_IMPORT_GENERATION:
            raise QueueImportCancelled()
        yield


def claim_playback_intent() -> int:
    """Bind a series import to the claim made by its first play, before any I/O."""
    intent = player.claim_playback_intent()
    if getattr(_QUEUE_IMPORT_LOCAL, "generation", None) is not None:
        _QUEUE_IMPORT_LOCAL.intent = intent
    return intent


def play_now(
    item_or_text,
    use_resolver: bool,
    cec: bool | None,
    clear_queue: bool,
    mode: str,
    start_pos: float | None = None,
    raise_on_superseded: bool = False,
    playback_intent: int | None = None,
    pause: bool = False,
):
    """Start playing an item or raw URL immediately.

    ``start_pos`` is forwarded only when set: ``None`` is ``play_item``'s own
    default, and existing test doubles for ``player.play_item`` don't all
    accept the parameter.
    """
    if getattr(_QUEUE_IMPORT_LOCAL, "generation", None) is not None:
        with queue_commit():
            pass
        if playback_intent is None:
            playback_intent = claim_playback_intent()
        else:
            _QUEUE_IMPORT_LOCAL.intent = playback_intent
    kwargs: dict[str, Any] = {
        "use_resolver": use_resolver,
        "cec": cec,
        "clear_queue": clear_queue,
        "mode": mode,
    }
    if pause:
        kwargs["pause"] = True
    if start_pos is not None:
        kwargs["start_pos"] = start_pos
    if raise_on_superseded:
        kwargs["raise_on_superseded"] = True
    if playback_intent is not None:
        kwargs["playback_intent"] = playback_intent
    player.clear_last_play_superseded()
    return player.play_item(item_or_text, **kwargs)


def session_identity(now: dict | None) -> tuple:
    """Track and clock enrichment can replace the dictionary without changing media."""
    now = now or {}
    return tuple(now.get(key) for key in (
        "started", "provider", "history_id", "id", "url", "playlist_pos",
        "jellyfin_item_id", "browse_server_id", "plex_item_id",
        "jellyfin_media_source_id", "jellyfin_play_session_id",
        "jellyfin_controlling_user_id", "_jellyfin_metadata_user_id",
    ))


def sample_generation(intent: int, now: dict | None, session: str, runtime: dict) -> str:
    pos = runtime.get("mpv_runtime_playlist_pos")
    if type(pos) is not int or pos < 0:
        pos = (now or {}).get("playlist_pos")
    identity = (
        intent, session in ("closed", "idle"), session_identity(now),
        runtime.get("playback_instance"), pos if type(pos) is int and pos >= 0 else 0,
    )
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def playback_generation() -> str:
    intent = player.current_playback_intent()
    runtime = player._qt_shell_runtime_snapshot() or {}
    with state.SESSION_LOCK:
        return sample_generation(intent, state.NOW_PLAYING, state.SESSION_STATE, runtime)


def playback_generation_matches(expected: str) -> bool:
    return expected == playback_generation()


def require_generation(expected: str | None) -> None:
    if expected is not None and not playback_generation_matches(expected):
        raise HTTPException(409, "superseded")


def claim_control_intent(expected_generation: str | None) -> int:
    """Compare and claim after resolution, never superseding an intervening Play."""
    if expected_generation is None:
        return player.claim_playback_intent()
    observed = player.current_playback_intent()
    require_generation(expected_generation)
    intent = player._claim_playback_intent_if_current(observed)
    if intent is None:
        raise HTTPException(409, "superseded")
    return intent


def _seconds(value: object) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def playback_seek_capabilities(now: dict | None, runtime_snapshot: dict) -> dict:
    """Compute bounds from a single raw Qt sample, without querying the player."""
    now = now or {}
    prop = player._project_plex_conversion_property
    position = prop("time-pos", _seconds(runtime_snapshot.get("mpv_runtime_time_pos")), now=now)
    duration = prop("duration", _seconds(runtime_snapshot.get("mpv_runtime_duration")), now=now)
    offset = prop("time-pos", 0.0, now=now)
    rtsp = now.get("provider") == "rtsp" or any(
        media_identity.is_rtsp_url(now.get(key)) for key in ("stream", "url")
    )
    relay = player._relay_token_from_url(str(now.get("stream") or ""))
    progressive = relay and not now.get("_postlive_spool_path")
    live = rtsp or (not relay and player._item_looks_like_live_stream(now))
    dvr = player.extract_dvr_status(
        runtime_snapshot.get("mpv_runtime_demuxer_cache_state"),
        pos=position, dur=duration, is_live=live and not rtsp,
    )
    conversion = now.get("provider") == "plex" and now.get("plex_stream_mode") in ("remux", "transcode")
    if rtsp or progressive:
        seekable = False
    elif live:
        seekable = bool(dvr and dvr["seekable"])
    elif conversion:
        seekable = bool(now.get("plex_item_id"))
    else:
        seekable = runtime_snapshot.get("mpv_runtime_seekable") is not False
    return {
        "seekable": seekable, "live": live, "dvr": dvr,
        "can_skip_relative": seekable and (not live or position is not None),
        "position": position, "duration": duration, "clock_offset": offset,
        "clock_projected": conversion,
    }


def _seek_transition_hold_sec() -> float:
    return env_float("RELAYTV_SEEK_TRANSITION_HOLD_SEC", 6.0, minimum=2.0, maximum=20.0)


def _begin_seek() -> None:
    hold = _seek_transition_hold_sec()
    suppress_auto_next(hold, extend_only=True)
    try:
        player._mark_playback_transition(hold)
    except Exception:
        pass


def _seek_result(result: dict, action: str = "seek") -> dict:
    if not isinstance(result, dict) or result.get("error") != "success":
        raise HTTPException(500, f"{action} failed: {result}")
    return dict(result)


def _seek_live_cache_result(target_sec=None, *, dvr: dict) -> dict:
    start, end = dvr["buffer_start"], dvr["live_edge"]
    target = end - 0.5 if target_sec is None else max(start, min(target_sec, end - 0.5))
    return _seek_result(player.mpv_command(["seek", target, "absolute+exact"]))


def _qt_runtime_seek_via_time_pos(
    target_sec: float, *, duration: float | None, expected_generation: str | None = None,
) -> dict:
    intent = player.current_playback_intent()
    require_generation(expected_generation)
    target = max(0.0, target_sec)
    if duration and duration > 0:
        target = min(target, duration)
    result = player.mpv_set_result("time-pos", target)
    require_generation(expected_generation)
    result = _seek_result(result)
    if not player.run_if_playback_intent_current(
        intent, lambda: player.note_playback_seek(target)
    ) and expected_generation is not None:
        raise HTTPException(409, "superseded")
    return result


def _legacy_seek_capabilities(now: dict, props: dict, *, explicit_live: bool) -> dict:
    # The web remote and HA historically let mpv attempt any VOD seek and
    # allowed live cache seeks on every live provider, including RTSP.
    live = explicit_live or player._item_looks_like_live_stream(now)
    position = _seconds(props.get("time-pos"))
    duration = _seconds(props.get("duration"))
    dvr = player.extract_dvr_status(
        props.get("demuxer-cache-state"), pos=position, dur=duration, is_live=True,
    ) if live else None
    return {
        "live": live, "position": position, "duration": duration, "dvr": dvr,
        "seekable": not live or bool(dvr and dvr["seekable"]),
    }


def _seek(value: float | None, *, relative: bool, expected_generation: str | None) -> dict:
    require_generation(expected_generation)
    if value is not None and not math.isfinite(value):
        raise HTTPException(422, "Seek position must be finite")
    now = state.NOW_PLAYING or {}
    fenced = expected_generation is not None
    intent = player.current_playback_intent()
    if (
        value is not None and str(now.get("provider") or "").strip().lower() == "plex"
        and (fenced or relative or not player._item_looks_like_live_stream(now))
    ):
        result = seek_plex_conversion(
            delta_sec=value if relative else None, target_sec=None if relative else value,
            expected_generation=expected_generation,
        )
        if result:
            if fenced and result.get("superseded"):
                raise HTTPException(409, "superseded")
            return result
        if fenced and now.get("plex_stream_mode") in ("remux", "transcode"):
            raise HTTPException(409, "Plex playback position is unavailable")

    keys = ["time-pos", "duration", "seekable", "demuxer-cache-state"]
    try:
        try:
            props = player.mpv_get_many(keys, fresh=True)
        except TypeError:
            props = player.mpv_get_many(keys)
    except Exception:
        props = {}
    require_generation(expected_generation)
    if fenced:
        caps = playback_seek_capabilities(now, {
            player._QT_MPV_FIELDS[k]: v for k, v in props.items() if k in player._QT_MPV_FIELDS
        })
    else:
        caps = _legacy_seek_capabilities(now, props, explicit_live=value is None)
    current = caps["position"]
    if caps["live"] and relative and current is None:
        raise HTTPException(409, "Live DVR playback position is unavailable")
    if not caps["seekable"] or (value is None and not caps["live"]):
        raise HTTPException(409, "Live DVR cache is not seekable yet" if caps["live"] else "Not seekable")
    if relative and not caps["live"]:
        recent = player.active_playback_seek_baseline(now)
        if recent is not None:
            pos, at = recent
            age = max(0.0, time.time() - at)
            if age < 1.5 and (current is None or abs(current - pos) > 2.0):
                current = pos + age
    target = (current + value if current is not None else None) if relative else value
    qt = not caps["live"] and target is not None and player._qt_shell_runtime_accepts_mpv_commands()
    # Serialize seeks with CEC, but let Stop and Play retire a blocked acknowledgement.
    with player.seek_command(), player.control_dispatch(expected_generation):
        require_generation(expected_generation)
        _begin_seek()
        if caps["live"]:
            dvr = caps["dvr"]
            to_live = target is None or (
                relative and value > 0 and dvr["delay_sec"] <= value + 2.0
            ) or (
                fenced and not relative and target >= dvr["buffer_start"] + 0.98 * (
                    dvr["live_edge"] - dvr["buffer_start"]
                )
            )
            result = _seek_live_cache_result(None if to_live else target, dvr=dvr)
            require_generation(expected_generation)
            if to_live:
                result["action"] = "live"
            return result
        if qt:
            return _qt_runtime_seek_via_time_pos(
                target, duration=caps["duration"], expected_generation=expected_generation,
            )
        result = player.mpv_command(["seek", value, "relative" if relative else "absolute"])
        require_generation(expected_generation)
        result = _seek_result(result, "seek" if relative else "seek_abs")
        if relative and target is None:
            for fallback in (state.SESSION_POSITION, now.get("resume_pos")):
                pos = _seconds(fallback)
                if pos is not None and pos >= 0:
                    target = pos + value
                    break
        if target is not None:
            if not player.run_if_playback_intent_current(
                intent, lambda: player.note_playback_seek(max(0.0, target))
            ) and fenced:
                raise HTTPException(409, "superseded")
        return result


def seek_relative(delta_sec: float, *, expected_generation: str | None = None) -> dict:
    return _seek(float(delta_sec), relative=True, expected_generation=expected_generation)


def seek_absolute(target_sec: float, *, expected_generation: str | None = None) -> dict:
    return _seek(float(target_sec), relative=False, expected_generation=expected_generation)


def seek_to_live(*, expected_generation: str | None = None, require_playing: bool = True) -> dict:
    require_generation(expected_generation)
    if require_playing and not player.is_playing():
        require_generation(expected_generation)
        raise HTTPException(409, "Not playing")
    return _seek(None, relative=False, expected_generation=expected_generation)


def seek_plex_conversion(
    *,
    target_sec: float | None = None,
    delta_sec: float | None = None,
    expected_generation: str | None = None,
) -> dict[str, object] | None:
    """Restart a Plex conversion at a time offset so network seeks are reliable.

    Plex's single-response HTTP transcode is not byte-seekable. Direct Plex
    files and every other provider return ``None`` so their existing in-player
    seek path remains unchanged.
    """
    require_generation(expected_generation)
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if (
        not now
        or str(now.get("provider") or "").strip().lower() != "plex"
        or str(now.get("plex_stream_mode") or "").strip().lower() not in {"remux", "transcode"}
        or not now.get("plex_item_id")
    ):
        return None

    try:
        props = player.mpv_get_many(["time-pos", "duration", "pause"])
    except Exception:
        props = {}
    require_generation(expected_generation)
    try:
        if target_sec is not None:
            target = float(target_sec)
        else:
            current = props.get("time-pos")
            if current is None:
                current = state.SESSION_POSITION
            target = float(current) + float(delta_sec or 0.0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(target):
        return None
    target = max(0.0, target)
    try:
        # ``target`` is absolute library time. mpv's own duration belongs to the
        # zero-based conversion stream, so after resuming mid-item it is the
        # remainder, not the whole — clamping to it would drag a legitimate
        # forward seek backwards. _project_plex_conversion_property clamps with
        # the item duration for the same reason.
        duration = float(now.get("duration_sec") or props.get("duration"))
        if duration > 0.0:
            target = min(target, duration)
    except (TypeError, ValueError):
        pass

    was_paused = bool(props.get("pause")) or str(state.SESSION_STATE) == "paused"
    pause_reason = state.get_pause_reason() if was_paused else None
    intent = claim_control_intent(expected_generation)
    _begin_seek()
    try:
        restarted = play_now(
            dict(now),
            use_resolver=False,
            cec=None,
            clear_queue=False,
            mode="plex_seek",
            pause=was_paused,
            start_pos=target,
            raise_on_superseded=True,
            playback_intent=intent,
        )
    except player.PlaybackSupersededError:
        return {
            "error": "success",
            "request_id": "plex-conversion-seek",
            "ack_observed": False,
            "ack_reason": "playback_superseded",
            "superseded": True,
            "position": target,
            "now_playing": state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else {},
        }
    if was_paused:
        should_persist_pause = False

        if player.playback_intent_current(intent):
            pause_result = player.mpv_set_result("pause", True)
            if not isinstance(pause_result, dict) or pause_result.get("error") != "success":
                raise RuntimeError("Plex seek could not restore the paused state")

        def _restore_pause() -> None:
            nonlocal should_persist_pause
            if mark_paused is _MARK_PAUSED_DEFAULT:
                _record_paused(True, reason=pause_reason, persist=False)
                should_persist_pause = True
            else:
                mark_paused(True)

        if not player.apply_playback_intent(intent, _restore_pause):
            return {
                "error": "success",
                "request_id": "plex-conversion-seek",
                "ack_observed": False,
                "ack_reason": "playback_superseded",
                "superseded": True,
                "position": target,
                "now_playing": state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else {},
            }
        if should_persist_pause:
            state.persist_session()
            player._emit_plex_timeline_from_now(
                restarted if isinstance(restarted, dict) else state.NOW_PLAYING,
                "paused",
            )
    return {
        "error": "success",
        "request_id": "plex-conversion-seek",
        "ack_observed": True,
        "ack_reason": "playback_restarted",
        "position": target,
        "now_playing": restarted,
    }


def queue_item(item: dict) -> tuple[int, list[dict]]:
    """Append an item to the queue, persist, and warm the handoff caches.

    Returns ``(queue_length, queue_snapshot)`` for the caller's response and
    UI events; presentation (toasts, UI event push) stays with the caller.
    """
    with queue_commit():
        state.QUEUE.append(item)
        qlen = len(state.QUEUE)
        snapshot = list(state.QUEUE)
    state.persist_queue()
    try:
        player.prefetch_queue_item_stream(item)
    except Exception:
        pass
    try:
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    return qlen, snapshot


def remove_queue_items_by_id(queue_ids: set[str]) -> tuple[int, list[dict]]:
    """Remove only the accepted queue instances after a peer transfer.

    Selection and removal share one lock, including the whole-queue case.
    Missing instances are already gone; an equal URL is never a substitute.
    """
    with state.QUEUE_LOCK:
        kept = [item for item in state.QUEUE if state.queue_item_id(item) not in queue_ids]
        removed = len(state.QUEUE) - len(kept)
        if removed:
            state.QUEUE[:] = kept
        snapshot = list(state.QUEUE)
    if removed:
        state.persist_queue()
        try:
            player.prime_mpv_up_next_from_queue(force=True)
        except Exception:
            pass
    return removed, snapshot


def queue_items(items: list[dict]) -> tuple[int, list[dict]]:
    """Append several items at once, persisting and warming caches one time.

    Bulk transfers (a peer sending its queue) would otherwise rewrite
    ``queue.json`` and re-prime mpv's up-next per item, which is slow enough on
    a Pi to time out the sender while the import actually succeeds.
    """
    if not items:
        with state.QUEUE_LOCK:
            return len(state.QUEUE), list(state.QUEUE)
    snapshot = []

    def append_batch():
        with queue_commit():
            state.QUEUE.extend(items)
            snapshot.extend(state.QUEUE)

    intent = getattr(_QUEUE_IMPORT_LOCAL, "intent", None)
    if intent is None:
        append_batch()
    elif not player.apply_playback_intent(intent, append_batch):
        raise QueueImportCancelled("Series playback superseded")
    state.persist_queue()
    # Only the head can become the next handoff, so prefetching the rest here
    # buys nothing; the queue worker warms them as they approach the front.
    try:
        player.prefetch_queue_item_stream(snapshot[0] if snapshot else items[0])
    except Exception:
        pass
    try:
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    return len(snapshot), snapshot


def reserve_playlist_action(action: str) -> tuple[str, int | None]:
    """Choose Smart's behavior once, before extraction, and reserve its intent."""
    if action == "smart":
        busy = state.SESSION_STATE in {"playing", "paused"} or player.is_playing()
        action = "append" if busy else "play_now"
    return action, player.claim_playback_intent() if action == "play_now" else None


def retire_playlist_action(intent: int | None, *, before_load_only: bool = False) -> bool:
    return intent is None or player.retire_playback_intent_if_current(
        intent, before_load_only=before_load_only
    )


def discard_abandoned_playlist_load(retired_generation: int) -> None:
    """Stop an older, unpublished load if no new command has taken ownership."""
    with player.MPV_LOCK:
        if not player.playback_intent_current(retired_generation) or not player.has_uncommitted_playback_load():
            return
        player.stop_mpv(restart_splash=True)
        player.clear_uncommitted_playback_load(retired_generation)
        if state.NOW_PLAYING is None or state.SESSION_STATE == "closed":
            return
        committed = commit_drm_idle(retired_generation)
    if committed:
        state.persist_session()


def stage_playlist(
    items: list[dict], *, intent: int | None, preserved: dict | None = None
) -> dict | None:
    """Short queue commit, called under the import manager's cancellation lock.

    No disk or stream work belongs here. A playing import stages its tail while
    its first item resolves, and records the revision for conservative rollback.
    """
    result = {}

    def stage():
        with state.QUEUE_LOCK:
            if intent is None:
                state.QUEUE.extend(items)
            else:
                state.QUEUE[0:0] = items[1:] + ([preserved] if preserved else [])
            result["revision"] = state.queue_revision()
            result["snapshot"] = list(state.QUEUE)
        if intent is not None:
            suppress_auto_next(120.0)

    if intent is None:
        stage()
    elif not player.apply_playback_intent(intent, stage):
        return None
    return result


def refresh_playlist_result(items: list[dict], result: dict) -> dict:
    """Count live queue instances, including edits after playback completed."""
    with state.QUEUE_LOCK:
        snapshot = list(state.QUEUE)
        ids = {state.queue_item_id(entry) for entry in snapshot}
        queued = sum(
            bool(state.queue_item_id(entry)) and state.queue_item_id(entry) in ids
            for entry in items
        )
    return {**result, "added": queued, "queue_length": len(snapshot), "snapshot": snapshot}


def finish_playlist(
    items: list[dict], staged: dict, *, intent: int | None,
    preserved: dict | None, use_resolver: bool, cec: bool,
    commit_lock, still_current: Callable[[], bool],
) -> dict:
    """Resolve/play outside import locks and publish only the owned result."""
    state.persist_queue()
    outcome = "queued"
    playing_url = None
    if intent is not None:
        try:
            play_now(
                items[0], use_resolver=use_resolver, cec=cec,
                clear_queue=False, mode="playlist_start", playback_intent=intent,
                raise_on_superseded=True,
            )
            if player.playback_intent_current(intent):
                outcome = "playing"
                playing_url = items[0]["url"]
            else:
                outcome = "superseded"
        except Exception as exc:
            outcome = (
                "superseded" if isinstance(exc, player.PlaybackSupersededError)
                else "playback_failed"
            )
            # A Clear/reorder/new queue decision wins over a stale rollback.
            # Remove only our own interrupted copy; never replace a snapshot.
            with commit_lock:
                with state.QUEUE_LOCK:
                    unchanged = state.queue_revision() == staged["revision"]
                    if preserved is not None:
                        state.QUEUE[:] = [entry for entry in state.QUEUE if entry is not preserved]
                    if unchanged and still_current():
                        state.QUEUE.insert(0, items[0])
            logger.info("playlist_start_failed category=%s", type(exc).__name__)

        player.apply_playback_intent(intent, clear_auto_next_suppression)
    if intent is not None:
        state.persist_queue()
    result = refresh_playlist_result(items, {"outcome": outcome, "playing_url": playing_url})
    snapshot = result["snapshot"]
    try:
        if snapshot:
            player.prefetch_queue_item_stream(snapshot[0])
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    return result


def clear_queue() -> None:
    """Clear pending media; the import manager retires pending playlist starts."""
    global _QUEUE_IMPORT_GENERATION
    with state.QUEUE_LOCK:
        _QUEUE_IMPORT_GENERATION += 1
        state.QUEUE.clear()


def queue_item_next(item: dict) -> tuple[int, list[dict]]:
    """Insert an item at the front of the queue and warm the handoff caches."""
    with queue_commit():
        state.QUEUE.insert(0, item)
        qlen = len(state.QUEUE)
        snapshot = list(state.QUEUE)
    state.persist_queue()
    try:
        player.prefetch_queue_item_stream(item)
    except Exception:
        pass
    try:
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    return qlen, snapshot


def restore_superseded_queue_head(item: dict, revision: int) -> None:
    """Return a dequeued item only if no newer queue decision replaced it."""
    with state.QUEUE_LOCK:
        if state.queue_revision() != revision:
            return
        state.QUEUE.insert(0, item)
    state.persist_queue()


def _independent_next(pos: object, count: object) -> bool:
    return (
        type(pos) is int and type(count) is int and 0 <= pos < count - 1
        and not player.queue_preload_pending()
    )


@dataclass(frozen=True)
class _PendingNext:
    intent: int
    previous: tuple
    pos: int
    old_path: str


# Written under ADVANCE_LOCK. Never place mpv's private paths in media records.
_pending_next: _PendingNext | None = None


def pending_playlist_next() -> bool:
    pending = _pending_next
    return bool(
        pending and player.playback_intent_current(pending.intent)
        and state.SESSION_STATE not in ("closed", "idle")
        and pending.previous == session_identity(state.NOW_PLAYING)
    )


def has_next_item(runtime_snapshot: dict | None = None) -> bool:
    if pending_playlist_next():
        return False
    with state.QUEUE_LOCK:
        if state.QUEUE:
            return True
    if runtime_snapshot is None:
        runtime_snapshot = player._qt_shell_runtime_snapshot()
        if runtime_snapshot is None:
            bounds = player._current_playlist_bounds()
            return bool(bounds and _independent_next(*bounds))
    return _independent_next(
        runtime_snapshot.get("mpv_runtime_playlist_pos"), runtime_snapshot.get("mpv_runtime_playlist_count")
    )


def _confirm_playlist_advance(
    intent: int, pos: int, old_path: str, sleep: Callable[[float], None],
) -> dict | None:
    """Position can lead path, and both can lead time-pos by several seconds."""
    deadline = time.monotonic() + 3.0
    confirmed = None
    for attempt in range(61):
        if attempt:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep(min(0.05, remaining))
        try:
            props = player.mpv_get_many(["playlist-pos", "path", "time-pos", "pause"], fresh=True)
        except Exception:
            props = {}
        if not player.playback_intent_current(intent) or state.SESSION_STATE == "closed":
            raise HTTPException(409, "superseded")
        path = str(props.get("path") or "").strip()
        new_pos = props.get("playlist-pos")
        moved = type(new_pos) is int and new_pos >= 0 and new_pos != pos
        if path and path != old_path and (old_path or moved):
            return {**props, "playlist-pos": new_pos if moved else pos + 1}
        if moved and confirmed is None:
            # During teardown mpv may still report the outgoing path and clock.
            # Allow one Qt heartbeat for metadata, keeping the position proof
            # even if opening the new stream takes much longer.
            confirmed = {"playlist-pos": new_pos, "pause": props.get("pause")}
            deadline = min(deadline, time.monotonic() + 0.35)
    return confirmed


def advance_independent_playlist(*, expected_generation: str | None, poll_sleep=None) -> dict:
    """Advance an mpv-owned list under ADVANCE_LOCK, without locking out Stop."""
    global _pending_next
    runtime = player._qt_shell_runtime_snapshot() or {}
    count = runtime.get("mpv_runtime_playlist_count")
    pos = runtime.get("mpv_runtime_playlist_pos")
    if count is None:
        cached = player._mpv_cache_get_many(["playlist-pos", "playlist-count"], max_age_sec=3)
        pos, count = cached.get("playlist-pos"), cached.get("playlist-count")
    if type(count) is int and (count <= 1 or (type(pos) is int and pos >= count - 1)):
        raise QueueAdvanceEmptyError("Queue is empty")

    intent = player.current_playback_intent()
    previous = session_identity(state.NOW_PLAYING)
    generation = playback_generation() if expected_generation is None else expected_generation
    require_generation(generation)
    initial = player.mpv_get_many(["playlist-pos", "playlist-count", "path"], fresh=True)
    pos, count = initial.get("playlist-pos"), initial.get("playlist-count")
    old_path = str(
        initial.get("path") or runtime.get("mpv_runtime_path")
        or (state.NOW_PLAYING or {}).get("stream") or ""
    ).strip()
    require_generation(generation)
    with state.QUEUE_LOCK:
        queued = bool(state.QUEUE)
    if queued or not _independent_next(pos, count) or state.SESSION_STATE == "closed":
        raise QueueAdvanceEmptyError("Queue is empty")
    suppress_auto_next(player.queue_handoff_suppress_sec(), extend_only=True)
    # Weak mode cannot stop playback if the playlist shrank since the read.
    with player.control_dispatch(generation):
        result = player.mpv_command(["playlist-next", "weak"])
    if not player.playback_intent_current(intent):
        raise HTTPException(409, "superseded")
    if result.get("error") != "success":
        raise HTTPException(409, "Playlist advance refused")
    player._mpv_cache_clear_media_state()

    pending = _PendingNext(intent, previous, pos, old_path)
    props = _confirm_playlist_advance(intent, pos, old_path, poll_sleep or time.sleep)
    if props is None:
        _pending_next = pending
        return pending_next_result()
    return _publish_playlist_advance(pending, props)


def pending_next_result() -> dict:
    return {
        "status": "pending", "method": "mpv_playlist_next",
        "ack_observed": False, "ack_reason": "control_pending",
    }


def reconcile_playlist_next(props: dict) -> bool:
    """Called by the session tracker under ADVANCE_LOCK after a slow open."""
    global _pending_next
    pending = _pending_next
    if not pending_playlist_next():
        _pending_next = None
        return False
    path = str(props.get("path") or "").strip()
    pos = props.get("playlist-pos")
    moved = type(pos) is int and pos >= 0 and pos != pending.pos
    if not moved and not (path and pending.old_path and path != pending.old_path):
        return False
    if not path or path == pending.old_path:
        props = {"pause": props.get("pause")}
    _publish_playlist_advance(pending, {**props, "playlist-pos": pos if moved else pending.pos + 1})
    _pending_next = None
    return True


def _publish_playlist_advance(pending: _PendingNext, props: dict) -> dict:
    intent = pending.intent
    previous = state.NOW_PLAYING
    path = str(props.get("path") or "").strip()
    new_pos = props["playlist-pos"]
    provider = player.provider_from_url(path)
    if (previous or {}).get("provider") == "iptv":
        provider = "iptv"
    safe_url = f"playlist://item/{uuid.uuid4().hex}"
    position = _seconds(props.get("time-pos")) or 0.0
    paused = bool(props.get("pause"))
    item = {
        "url": safe_url, "input": safe_url, "stream": safe_url, "provider": provider,
        "title": f"Playlist item {new_pos + 1}", "mode": "next", "started": int(time.time()),
        "playlist_pos": new_pos, "resume_pos": position, "_playback_started_pos": 0.0,
    }

    def publish() -> None:
        if state.SESSION_STATE == "closed" or session_identity(state.NOW_PLAYING) != pending.previous:
            raise HTTPException(409, "superseded")
        player.note_playback_started(0.0)
        player._add_history_entry(item, persist=False)
        player.remember_playlist_path(safe_url, path)
        state.update_session(
            now_playing=item, session_state="paused" if paused else "playing",
            pause_reason=state.get_pause_reason() if paused else None, session_position=position,
            new_control=True, persist=False,
        )

    if player._LAST_MPV_SUB_FORCED_OFF or player._LAST_MPV_SUB_HIDDEN:
        player._sync_mpv_language_preferences(provider=item["provider"], reset_when_unset=True)
    if not player.apply_playback_intent(intent, publish):
        raise HTTPException(409, "superseded")
    player.update_history_progress(previous, force=True)
    state.persist_history()
    state.persist_session()
    if not player.playback_intent_current(intent):
        raise HTTPException(409, "superseded")
    return {"status": "playing_next", "method": "mpv_playlist_next", "now_playing": item}


def advance_queue(
    *,
    mode: str,
    expected_generation: str | None = None,
    prefer_playlist_next: bool = False,
    poll_sleep: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Advance playback to the next queue item.

    ``poll_sleep`` is forwarded only when set (``None`` is the callee default
    and existing test doubles assert the exact kwargs they receive).
    """
    kwargs: dict[str, Any] = {"mode": mode, "prefer_playlist_next": prefer_playlist_next}
    if expected_generation is not None:
        require_generation(expected_generation)
        kwargs["expected_generation"] = expected_generation
    if poll_sleep is not None:
        kwargs["poll_sleep"] = poll_sleep
    return player.advance_queue_playback(**kwargs)


def commit_drm_idle(intent: int) -> bool:
    """Publish idle under the ended intent. Caller holds MPV_LOCK and persists later."""

    def _commit() -> None:
        state.update_session(
            now_playing=None, session_state="idle", session_position=None, persist=False
        )

    return player.run_if_playback_intent_current(intent, _commit)


def natural_end(*, drm_owner: tuple[object, int] | None = None) -> str:
    """Handle a confirmed natural end of playback (Phase 3 M6).

    Called by the player's autoplay monitor once its telemetry confirms
    playback ended without user intent: advance the queue if there is one,
    otherwise transition to the idle surface. Detection (idle confirmation,
    transition guards, suppression window) stays with the monitor; this is
    the decision policy. Returns the action taken, for logging/tests.
    """

    def _go_idle() -> str:
        if drm_owner is None:
            committed = player._handle_playback_idle_no_queue()
        else:
            committed = player._handle_playback_idle_no_queue(drm_owner=drm_owner)
        return "superseded" if committed is False else "idle"

    if drm_owner is not None and (
        player.MPV_PROC is not drm_owner[0] or not player.playback_intent_current(drm_owner[1])
    ):
        return "superseded"
    # A temporary clip that still owns playback returns to what it
    # interrupted; advancing the queue here would strand the restore.
    if complete_temporary_playback_on_natural_end():
        return "temporary_restored"
    with state.QUEUE_LOCK:
        has_queue = bool(state.QUEUE)
    if not has_queue:
        # Avoid flashing idle above video during native handoff gaps.
        if player.playback_transitioning() or player.auto_next_transitioning():
            return "hold_transition"
        if player._session_already_idle_without_queue():
            return "already_idle"
        return _go_idle()

    # The queue-empty handler above owns failure attribution for its branch.
    # Record here only when a successor is about to start; otherwise the same
    # ended item is reported twice. This must still happen before advance_queue
    # because the successor's play_item moves the mpv log boundary.
    ended_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    try:
        player.note_playback_failure_if_no_progress(ended_now)
    except Exception:
        pass

    player._set_auto_next_transition(True)
    try:
        advance_queue(mode="auto_next", prefer_playlist_next=True)
        player.close_postlive_relay_for_item(
            ended_now,
            reason="playback ended",
            exclude_token=player._relay_token_from_url(
                str((state.NOW_PLAYING or {}).get("stream") or "")
            )
            if isinstance(state.NOW_PLAYING, dict)
            else "",
        )
        return "advanced"
    except QueueAdvanceEmptyError:
        return _go_idle()
    except QueueAdvanceSuppressedError:
        return "suppressed"
    except Exception as exc:
        logger.warning("auto_next_failed error=%s", exc)
        suppress_auto_next(3.0)
        return "failed"
    finally:
        player._set_auto_next_transition(False)


def stop_all(*, restart_splash: bool | None = None, retire_intents: bool = True) -> None:
    """Stop the playback process (optionally restoring the splash/idle surface).

    ``restart_splash`` is forwarded only when the caller specifies it, both to
    keep ``player.stop_mpv``'s own default authoritative and because existing
    test doubles for it don't all accept the parameter.
    """
    # Terminal: a play still resolving must not load into the runtime this is
    # tearing down. Retiring here rather than inside player.stop_mpv keeps
    # start_mpv's internal teardown from superseding the play it is starting.
    if retire_intents:
        player.retire_playback_intents("stop_all")
    if restart_splash is None:
        player.stop_mpv()
    else:
        player.stop_mpv(restart_splash=restart_splash)


def stop_keep_shell(*, retire_intents: bool = True) -> bool:
    """Stop playback while keeping the Qt shell alive for the idle surface."""
    if retire_intents:
        player.retire_playback_intents("stop_keep_shell")
    return player.stop_playback_keep_qt_shell()


def suppress_auto_next(seconds: float, *, extend_only: bool = False) -> None:
    """Suppress queue auto-advance for ``seconds`` from now.

    ``extend_only`` keeps a longer existing suppression window instead of
    shortening it (the advance-handoff guard semantics in player.py).
    """
    until = time.time() + float(seconds)
    if extend_only:
        until = max(float(state.AUTO_NEXT_SUPPRESS_UNTIL or 0.0), until)
    state.AUTO_NEXT_SUPPRESS_UNTIL = until


def clear_auto_next_suppression() -> None:
    """Allow queue auto-advance again immediately."""
    state.AUTO_NEXT_SUPPRESS_UNTIL = 0.0


# --- close / resume semantics (Phase 3 M5) ---------------------------------
#
# Transition cores moved from routes; HTTP guards, response shaping
# (_control_ack_payload), UI events, and the Jellyfin stopped hint stay with
# the route handlers.


def _sample_active_pos_and_duration(
    now_item: dict | None,
    *,
    is_rtsp: bool,
    swallow_errors: bool,
) -> tuple[Any, Any]:
    """Read mpv position/duration only when mpv's active path matches ``now_item``."""
    pos = None
    dur = None
    raw_path = None
    try:
        cand_path = player.mpv_get("path")
        if isinstance(cand_path, str) and cand_path.strip():
            raw_path = cand_path.strip()
    except Exception:
        raw_path = None
    if raw_path is not None and not player._telemetry_matches_active_playback_path(
        raw_path, now_item
    ):
        return None, None
    if swallow_errors:
        try:
            pos = None if is_rtsp else player.mpv_get("time-pos")
        except Exception:
            pos = None
        try:
            dur = player.mpv_get("duration")
        except Exception:
            dur = None
    else:
        pos = None if is_rtsp else player.mpv_get("time-pos")
        dur = player.mpv_get("duration")
    if player._is_progressive_postlive_item(now_item):
        dur = None
    return pos, dur


def can_preserve_closed_session() -> bool:
    """Return True only when user stop/close should keep a resumable item."""
    try:
        if bool(getattr(player, "native_qt_playback_explicitly_ended", lambda: False)()):
            return False
    except Exception:
        pass
    try:
        return bool(player.is_playing()) and isinstance(state.NOW_PLAYING, dict)
    except Exception:
        return False


_PRESERVE_CLAIMS: dict[int, int] = {}
_PRESERVE_COMMITTED: set[int] = set()


def _extract_item_url(item: object, fallback_url: str | None = None) -> str:
    raw = ""
    if isinstance(item, dict):
        raw = str(item.get("url") or fallback_url or "").strip()
    elif isinstance(item, str):
        raw = item.strip()
    elif fallback_url:
        raw = str(fallback_url).strip()
    if not raw:
        return ""
    return resolver.normalize_shared_url(resolver.extract_first_url(raw))


def same_playback_item(
    left: object,
    right: object,
    *,
    left_url: str | None = None,
    right_url: str | None = None,
) -> bool:
    """Return True when two playback items or requests refer to the same media target."""
    if left is None or right is None:
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        left_hist = str(left.get("history_id") or "").strip()
        right_hist = str(right.get("history_id") or "").strip()
        if left_hist and right_hist and left_hist == right_hist:
            return True

        left_iptv = (
            str(left.get("iptv_source_id") or "").strip(),
            str(left.get("iptv_channel_id") or "").strip(),
        )
        right_iptv = (
            str(right.get("iptv_source_id") or "").strip(),
            str(right.get("iptv_channel_id") or "").strip(),
        )
        if (any(left_iptv) and not all(left_iptv)) or (any(right_iptv) and not all(right_iptv)):
            return False
        if all(left_iptv) and all(right_iptv):
            return left_iptv == right_iptv

        left_plex = str(left.get("plex_item_id") or "").strip()
        right_plex = str(right.get("plex_item_id") or "").strip()
        if left_plex and right_plex:
            return left_plex == right_plex

        left_jf = str(left.get("jellyfin_item_id") or "").strip().lower().replace("-", "")
        right_jf = str(right.get("jellyfin_item_id") or "").strip().lower().replace("-", "")
        if left_jf and right_jf:
            left_srv = str(left.get("browse_server_id") or "jf_primary").strip() or "jf_primary"
            right_srv = str(right.get("browse_server_id") or "jf_primary").strip() or "jf_primary"
            return left_jf == right_jf and left_srv == right_srv

    u_left = _extract_item_url(left, left_url)
    u_right = _extract_item_url(right, right_url)
    if not u_left or not u_right:
        return False
    placeholder_urls = {
        "https://plex.invalid/item",
        "https://iptv.invalid/channel",
        "https://jellyfin.invalid/item",
    }
    if u_left in placeholder_urls or u_right in placeholder_urls:
        return False
    if resolver.is_youtube_url(u_left) and resolver.is_youtube_url(u_right):
        vid_left = resolver.youtube_id_from_url(u_left)
        vid_right = resolver.youtube_id_from_url(u_right)
        if vid_left and vid_right:
            return vid_left == vid_right
    return u_left == u_right


def _deferred_jellyfin_resume(item: dict) -> dict | None:
    """Keep the catalog identity and track choices, never a stopped encoding."""
    iid = str(item.get("jellyfin_item_id") or "").strip()
    sid = str(item.get("browse_server_id") or "").strip()
    if (
        not iid
        or sid.lower() == "external"
        or str(item.get("provider") or "").strip().lower() not in {"jellyfin", "emby"}
    ):
        return None
    if not (
        str(item.get("jellyfin_stream_mode") or "").strip().lower() in {"transcode", "remux"}
        or item.get("jellyfin_play_session_id")
        or any(
            "playsessionid=" in str(item.get(k) or "").lower()
            for k in ("url", "stream", "_resolved_stream")
        )
    ):
        return None
    deferred = dict(item)
    deferred["url"] = media_identity.build_jellyfin_sentinel_url(
        iid, server_id=sid, media_source_id=item.get("jellyfin_media_source_id")
    )
    for key in (
        "input", "stream", "audio", "_resolved_stream", "_resolved_audio",
        "_resolved_source_url", "_resolved_at", "jellyfin_play_session_id",
        "jellyfin_transcode_device_id", "jellyfin_stopped_emitted",
    ):
        deferred.pop(key, None)
    return deferred


def preserve_current_to_queue_front(
    replacement: object = None, *, capture_only: bool = False
) -> dict | None:
    """Capture active playback with resume metadata; optionally defer insertion."""
    if not player.is_playing():
        return None
    now = state.NOW_PLAYING
    if not isinstance(now, dict):
        return None
    if replacement is not None and same_playback_item(now, replacement):
        return None
    with state.QUEUE_LOCK:
        queue_head = state.QUEUE[0] if state.QUEUE else None
        if (
            not capture_only and isinstance(queue_head, dict)
            and queue_head.get("_relaytv_interrupt_preserved") is True
        ):
            head_id = id(queue_head)
            if (
                _PRESERVE_CLAIMS.get(head_id, 0) > 0
                and head_id not in _PRESERVE_COMMITTED
                and same_playback_item(now, queue_head)
            ):
                _PRESERVE_CLAIMS[head_id] = _PRESERVE_CLAIMS[head_id] + 1
                return queue_head
            return None

    pos = None
    dur = None
    with player.MPV_LOCK:
        try:
            pos = player.mpv_get("time-pos")
        except Exception:
            pos = None
        try:
            dur = player.mpv_get("duration")
        except Exception:
            dur = None
    try:
        pos_f = float(pos) if pos is not None else None
    except Exception:
        pos_f = None

    url = now.get("url")
    if not isinstance(url, str) or not url.strip():
        return None

    iptv_sid = str(now.get("iptv_source_id") or "").strip()
    iptv_cid = str(now.get("iptv_channel_id") or "").strip()
    is_iptv = (
        str(now.get("provider") or "").strip().lower() == "iptv"
        and bool(iptv_sid)
        and bool(iptv_cid)
    )
    plex_item_id = str(now.get("plex_item_id") or "").strip()
    is_plex = str(now.get("provider") or "").strip().lower() == "plex" and bool(plex_item_id)
    is_rtsp = str(now.get("provider") or "").strip().lower() == "rtsp"

    preserved = {
        # Catalog providers keep only opaque references; temporary or
        # credential-bearing stream URLs are re-resolved at replay time.
        "url": (
            f"https://iptv.invalid/{iptv_sid}/{iptv_cid}"
            if is_iptv
            else ("https://plex.invalid/item" if is_plex else url.strip())
        ),
        "title": now.get("title")
        or (
            "IPTV channel"
            if is_iptv
            else ("Plex item" if is_plex else (public_media.sanitize_public_url(url.strip()) or url.strip()))
        ),
        "provider": now.get("provider"),
        "_relaytv_interrupt_preserved": True,
        "_relaytv_interrupt_preserved_at": int(time.time()),
    }
    if isinstance(now.get("channel"), str) and now.get("channel"):
        preserved["channel"] = now.get("channel")
    if isinstance(now.get("thumbnail"), str) and now.get("thumbnail"):
        preserved["thumbnail"] = now.get("thumbnail")
    if isinstance(now.get("thumbnail_local"), str) and now.get("thumbnail_local"):
        preserved["thumbnail_local"] = now.get("thumbnail_local")
    if isinstance(now.get("jellyfin_item_id"), str) and now.get("jellyfin_item_id"):
        preserved["jellyfin_item_id"] = now.get("jellyfin_item_id")
    if isinstance(now.get("jellyfin_media_source_id"), str) and now.get("jellyfin_media_source_id"):
        preserved["jellyfin_media_source_id"] = now.get("jellyfin_media_source_id")
    for jf_str_key in (
        "jellyfin_play_session_id",
        "jellyfin_controlling_user_id",
        "jellyfin_stream_mode",
        "jellyfin_stream_reason",
        "browse_server_id",
        "browse_server_type",
        "audio_language",
        "subtitle_language",
        "jellyfin_audio_language",
        "jellyfin_subtitle_language",
    ):
        if isinstance(now.get(jf_str_key), str) and now.get(jf_str_key):
            preserved[jf_str_key] = now[jf_str_key]
    for jf_idx_key in ("jellyfin_audio_stream_index", "jellyfin_subtitle_stream_index"):
        if now.get(jf_idx_key) is not None and str(now.get(jf_idx_key)).strip() != "":
            preserved[jf_idx_key] = now[jf_idx_key]
    if isinstance(now.get("audio_streams"), list):
        preserved["audio_streams"] = list(now["audio_streams"])
    if isinstance(now.get("subtitle_streams"), list):
        preserved["subtitle_streams"] = list(now["subtitle_streams"])
    if isinstance(now.get("history_id"), str) and now.get("history_id"):
        preserved["history_id"] = now.get("history_id")
    if is_iptv:
        # Carry the opaque references so replay re-resolves the stream + headers.
        preserved["iptv_source_id"] = iptv_sid
        preserved["iptv_channel_id"] = iptv_cid
    elif is_plex:
        preserved["plex_item_id"] = plex_item_id
        for key in ("year", "subtitle", "duration_sec", "plex_video_height"):
            if now.get(key):
                preserved[key] = now[key]
        for key in (
            "plex_part_id",
            "plex_audio_id",
            "plex_subtitle_id",
            "plex_server_machine_id",
            "plex_stream_mode",
            "plex_container",
            "plex_video_codec",
            "plex_audio_codec",
            "type",
        ):
            if isinstance(now.get(key), str) and now.get(key):
                preserved[key] = now[key]
    else:
        # Cache resolved streams only for ordinary URL providers (never single-use
        # loopback post-live relay tokens or local spool paths).
        relay_token_fn = getattr(player, "_relay_token_from_url", lambda _u: "")
        resolved_stream = str(now.get("_resolved_stream") or "").strip()
        if resolved_stream and bool(relay_token_fn(resolved_stream)):
            resolved_stream = ""
        if not resolved_stream:
            now_stream = str(now.get("stream") or "").strip()
            if (
                now_stream
                and now_stream != url.strip()
                and not bool(relay_token_fn(now_stream))
                and not now_stream.startswith("/")
            ):
                resolved_stream = now_stream
        if resolved_stream:
            preserved["_resolved_source_url"] = url.strip()
            preserved["_resolved_stream"] = resolved_stream
            resolved_audio = str(now.get("_resolved_audio") or now.get("audio") or "").strip()
            if resolved_audio:
                preserved["_resolved_audio"] = resolved_audio
            try:
                preserved["_resolved_at"] = float(now.get("_resolved_at") or time.time())
            except Exception:
                preserved["_resolved_at"] = time.time()
    if pos_f is not None and not is_rtsp:
        preserved["resume_pos"] = pos_f
    player.update_history_progress(now, position_sec=pos_f, duration_sec=dur, force=True)

    preserved = _deferred_jellyfin_resume(preserved) or preserved
    if capture_only:
        return preserved

    with state.QUEUE_LOCK:
        queue_head = state.QUEUE[0] if state.QUEUE else None
        if isinstance(queue_head, dict) and queue_head.get("_relaytv_interrupt_preserved") is True:
            head_id = id(queue_head)
            if (
                _PRESERVE_CLAIMS.get(head_id, 0) > 0
                and head_id not in _PRESERVE_COMMITTED
                and same_playback_item(now, queue_head)
            ):
                _PRESERVE_CLAIMS[head_id] = _PRESERVE_CLAIMS[head_id] + 1
                return queue_head
            return None
        state.QUEUE.insert(0, preserved)
        _PRESERVE_CLAIMS[id(preserved)] = 1
        _PRESERVE_COMMITTED.discard(id(preserved))
        snapshot = {"queue": list(state.QUEUE), "saved_at": int(time.time())}
    try:
        state.persist_queue_payload(snapshot)
    except Exception:
        logger.warning("queue_persist_failed route=play_now_preserve")
    return preserved


def handoff_snapshot() -> dict[str, Any] | None:
    """Capture what is playing, for handing playback to another device.

    Read-only: it does not touch playback state. Returns ``None`` when there is
    nothing to hand off. IPTV sessions are excluded deliberately — their stream
    URLs are re-resolved from a local catalog the other device does not have.
    """
    intent = player.current_playback_intent()
    if not player.is_playing():
        return None
    now = state.NOW_PLAYING
    if not isinstance(now, dict):
        return None
    url = now.get("url")
    if not isinstance(url, str) or not url.strip():
        return None
    if str(now.get("provider") or "").strip().lower() == "iptv":
        return None
    if public_media.rtsp_item_has_credentials(now):
        return None

    pos = None
    dur = None
    with player.MPV_LOCK:
        try:
            pos = player.mpv_get("time-pos")
        except Exception:
            pos = None
        try:
            dur = player.mpv_get("duration")
        except Exception:
            dur = None
    try:
        position = float(pos) if pos is not None else None
    except Exception:
        position = None
    try:
        duration = float(dur) if dur is not None else None
    except Exception:
        duration = None
    if str(now.get("provider") or "").strip().lower() == "rtsp":
        position = None
    if not player.playback_intent_current(intent):
        return None
    return {
        "item": dict(now),
        "position": position,
        "duration": duration,
        "playback_intent": intent,
    }


def complete_peer_handoff(snapshot: dict, *, idle_surface_enabled: bool) -> bool:
    """Stop only the session we sent; leave a replacement entirely alone."""
    intent = snapshot.get("playback_intent")
    if not isinstance(intent, int):
        return False

    def finish() -> None:
        discard_interrupted_playback_state("peer_handoff")
        # Use the process adapters, not stop_all/clear_session: this callback
        # already owns retirement under the intent lock.
        kept_shell = idle_surface_enabled and player.stop_playback_keep_qt_shell()
        if not kept_shell:
            player.stop_mpv(restart_splash=idle_surface_enabled)
        player.close_postlive_relay_for_item(snapshot.get("item"), reason="peer handoff")
        state.update_session(
            now_playing=None,
            session_position=None,
            session_state="idle",
            persist=False,
        )
        # The autoplay worker advances remaining local entries. Do not start
        # a resolver inside this critical section or claim a newer Play here.
        clear_auto_next_suppression()

    with player.MPV_LOCK:
        completed = player.finish_playback_intent(intent, finish)
    if completed:
        state.persist_session()
    if not completed:
        logger.info("peer_handoff_teardown_skipped reason=playback_changed")
    return completed


def rollback_play_now_preserve(preserved: dict | None) -> list[dict] | None:
    """Remove a preserved queue-front item after a failed or superseded play-now.

    Returns the post-rollback queue snapshot when something was removed (the
    caller pushes the UI event), else None.
    """
    if preserved is None:
        return None
    removed = False
    pid = id(preserved)
    with state.QUEUE_LOCK:
        remaining = max(0, _PRESERVE_CLAIMS.get(pid, 0) - 1)
        if remaining > 0:
            _PRESERVE_CLAIMS[pid] = remaining
            return None
        _PRESERVE_CLAIMS.pop(pid, None)
        if pid in _PRESERVE_COMMITTED:
            _PRESERVE_COMMITTED.discard(pid)
            return None
        if state.QUEUE and (state.QUEUE[0] is preserved or state.QUEUE[0] == preserved):
            state.QUEUE.pop(0)
            removed = True
        if not removed:
            return None
        snapshot = {"queue": list(state.QUEUE), "saved_at": int(time.time())}
    try:
        state.persist_queue_payload(snapshot)
    except Exception:
        logger.warning("queue_persist_failed route=play_now_preserve_rollback")
    return list(snapshot["queue"])


def settle_play_now_preserve(
    preserved: dict | None,
    now_playing: object = None,
) -> bool:
    """Finalize a play-now preserve claim and drop a redundant self-preserved head.

    Returns True when a redundant interrupt-preserved queue head matching
    ``now_playing`` was removed from the front of the queue.
    """
    snapshot = None
    with state.QUEUE_LOCK:
        if preserved is not None:
            pid = id(preserved)
            remaining = max(0, _PRESERVE_CLAIMS.get(pid, 0) - 1)
            if remaining > 0:
                _PRESERVE_CLAIMS[pid] = remaining
                _PRESERVE_COMMITTED.add(pid)
            else:
                _PRESERVE_CLAIMS.pop(pid, None)
                _PRESERVE_COMMITTED.discard(pid)
        queue_head = state.QUEUE[0] if state.QUEUE else None
        if (
            isinstance(queue_head, dict)
            and queue_head.get("_relaytv_interrupt_preserved") is True
            and same_playback_item(queue_head, now_playing)
        ):
            removed_head = state.QUEUE.pop(0)
            _PRESERVE_CLAIMS.pop(id(removed_head), None)
            _PRESERVE_COMMITTED.discard(id(removed_head))
            snapshot = {"queue": list(state.QUEUE), "saved_at": int(time.time())}
    if snapshot is None:
        return False
    try:
        state.persist_queue_payload(snapshot)
    except Exception:
        logger.warning("queue_persist_failed route=play_now_preserve_settle")
    return True


def resume_paused_in_place() -> dict[str, Any] | None:
    """Unpause the current paused session in place.

    Returns the successful mpv control result (for the caller's ack payload),
    or None when there is nothing to resume or the unpause failed.
    """
    with player.MPV_LOCK:
        sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower()
        now = getattr(state, "NOW_PLAYING", None)
        if sess != "paused" or not isinstance(now, dict):
            return None

        intent = player.current_playback_intent()
        try:
            result = player.mpv_set_result("pause", False)
        except Exception:
            return None
        if not isinstance(result, dict) or result.get("error") != "success":
            return None

        resumed = dict(now)
        resumed["closed"] = False
        suppress_auto_next(2.0)
        # One mutation, one write: the three-setter form persisted twice through
        # combinations the session was never conceptually in.
        state.update_session(now_playing=resumed, session_state="playing", pause_reason=None, new_control=True)
    if result.get("ack_observed") is not False:
        player.maybe_take_over_tv(False, intent=intent)
    player._emit_plex_timeline_from_now(resumed, "playing")
    return result


def close_current(
    *, idle_surface_enabled: bool, keep_shell_allowed: bool, expected_intent: int | None = None,
) -> dict[str, Any]:
    """Close the player, retaining a resumable session when possible.

    ``idle_surface_enabled`` and ``keep_shell_allowed`` are the caller's
    visual-surface decisions (idle dashboard/notification config and Qt shell
    backend availability) — surface policy stays out of the service. Returns
    the transition outcome; response shaping and notification/Jellyfin side
    effects stay with the caller.
    """
    result = {
        "preserve_resume": False, "position": None, "duration": None,
        "stopped_in_place": False, "stopped_now": None, "stopped_intent": None,
        "closed_playback": False, "superseded": False,
    }
    target = player.retire_playback_intents_for_close(expected_intent)
    if target is None:
        return {**result, "superseded": True}
    stopped_intent, timeline_now, already_closed = target
    if already_closed:
        result.update(preserve_resume=True, position=timeline_now.get("resume_pos"))
        if stopped_intent is None:
            return result

    with player.MPV_LOCK:
        if not player.playback_intent_current(stopped_intent):
            return {**result, "superseded": True}
        preserve_resume = timeline_now is not None
        if preserve_resume and not already_closed:
            try:
                preserve_resume = not player.native_qt_playback_explicitly_ended()
            except Exception:
                pass
        pos = dur = None
        retained = None
        if preserve_resume and not already_closed:
            is_rtsp = str(timeline_now.get("provider") or "").strip().lower() == "rtsp"
            pos, dur = _sample_active_pos_and_duration(
                timeline_now, is_rtsp=is_rtsp, swallow_errors=True,
            )
            if not is_rtsp and pos is None:
                pos = timeline_now.get("resume_pos")
            try:
                pos = float(pos) if pos is not None and math.isfinite(float(pos)) else None
            except (ValueError, TypeError, OverflowError):
                pos = None
            retained = dict(timeline_now, closed=True, closed_at=int(time.time()))
            if is_rtsp:
                retained.pop("resume_pos", None)
            elif pos is not None:
                retained["resume_pos"] = pos

        def finish() -> None:
            suppress_auto_next(3600 * 24)
            discard_interrupted_playback_state("close")
            if not already_closed:
                state.update_session(
                    session_state="closed" if preserve_resume else "idle",
                    session_position=pos, now_playing=retained, persist=False,
                )
            if idle_surface_enabled and keep_shell_allowed:
                result["stopped_in_place"] = bool(stop_keep_shell(retire_intents=False))
            if not result["stopped_in_place"]:
                stop_all(restart_splash=False, retire_intents=False)
                if not idle_surface_enabled:
                    # A resolving play may not have displaced the idle kiosk yet.
                    player.stop_splash_screen()

        # Play claims an intent before taking MPV_LOCK. Fence the commit and
        # local teardown together, but never hold the intent lock for sampling.
        if not player.run_if_playback_intent_current(stopped_intent, finish):
            return {**result, "superseded": True}
        player.clear_uncommitted_playback_load(stopped_intent)
        # Keep the display serialized while the idle process starts, but let
        # another Play claim its generation without waiting for that startup.
        if (
            idle_surface_enabled and not result["stopped_in_place"]
            and player.playback_intent_current(stopped_intent)
        ):
            player.restart_idle_surface()

    result.update(closed_playback=True, stopped_intent=stopped_intent)
    if already_closed:
        return result
    state.persist_session()
    player.close_postlive_relay_for_item(timeline_now, reason="session closed")

    if preserve_resume:
        player.update_history_progress(
            timeline_now,
            position_sec=pos,
            duration_sec=dur,
            force=True,
        )
    player._emit_plex_timeline_from_now(
        timeline_now,
        "stopped",
        position_sec=pos,
        duration_sec=dur,
    )
    result.update(preserve_resume=preserve_resume, position=pos, duration=dur, stopped_now=timeline_now)
    return result


def mark_jellyfin_stopped_emitted_if_current(now: dict[str, Any] | None) -> bool:
    """Atomically mark ``jellyfin_stopped_emitted`` if ``NOW_PLAYING`` still matches ``now``."""
    if not isinstance(now, dict):
        return False
    target_key = (
        str(now.get("history_id") or ""),
        now.get("started"),
        str(now.get("jellyfin_item_id") or ""),
        str(now.get("jellyfin_play_session_id") or ""),
        str(now.get("url") or ""),
    )
    updated = False
    with state.SESSION_LOCK:
        cur = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        if cur is not None:
            cur_key = (
                str(cur.get("history_id") or ""),
                cur.get("started"),
                str(cur.get("jellyfin_item_id") or ""),
                str(cur.get("jellyfin_play_session_id") or ""),
                str(cur.get("url") or ""),
            )
            if cur is now or cur_key == target_key:
                next_now = dict(cur)
                next_now["jellyfin_stopped_emitted"] = True
                state.NOW_PLAYING = next_now
                updated = True
    if updated:
        state.persist_session()
    return updated


def resume_session() -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Resume the closed session (best-effort).

    The caller validates that a closed session with an item exists. Returns
    ``(resumed_now_playing, resume_control_result_or_None)``.
    """
    now = state.NOW_PLAYING
    suppress_auto_next(2.0)

    stream = now.get("stream")
    audio = now.get("audio")
    pos = now.get("resume_pos")
    if pos is None:
        pos = getattr(state, "SESSION_POSITION", None)
    start_pos = None
    if str(now.get("provider") or "").strip().lower() != "rtsp":
        try:
            start_pos = player._normalize_start_pos(float(pos)) if pos is not None else None
        except Exception:
            start_pos = None

    # A Plex stream reference dies with the session that made it: closing
    # reports the item stopped, which releases the transcode and drops the
    # reference, so reloading the retained URL would only get a 404. Re-resolve
    # from the durable item instead — that also mints a conversion starting at
    # the resume offset, which the retained zero-based URL could not represent.
    plex_item = str(now.get("provider") or "").strip().lower() == "plex" and bool(
        str(now.get("plex_item_id") or "").strip()
    )
    jellyfin_source = _deferred_jellyfin_resume(now)
    postlive_stream = bool(
        isinstance(stream, str)
        and stream.strip()
        and bool(getattr(player, "_relay_token_from_url", lambda _u: "")(stream))
    )
    resume_result: dict[str, Any] | None = None
    if (
        plex_item
        or jellyfin_source is not None
        or postlive_stream
        or not isinstance(stream, str)
        or not stream.strip()
    ):
        resume_source = jellyfin_source or dict(now)
        if str(resume_source.get("provider") or "").strip().lower() == "rtsp":
            resume_source.pop("resume_pos", None)
        if postlive_stream:
            resume_source.pop("stream", None)
            resume_source.pop("_resolved_stream", None)
        intent = player.claim_playback_intent()
        resumed = play_now(
            resume_source,
            use_resolver=not plex_item and jellyfin_source is None,
            cec=False,
            clear_queue=False,
            mode="resume",
            start_pos=start_pos,
            playback_intent=intent,
        )
        should_persist_resumed = False

        def _finalize_resolved_resume() -> None:
            nonlocal resumed, resume_result, should_persist_resumed
            if isinstance(resumed, dict) and resumed.get("closed"):
                resumed = dict(resumed)
                resumed["closed"] = False
                state.update_session(
                    now_playing=resumed,
                    session_state="playing",
                    pause_reason=None,
                    persist=False,
                )
                should_persist_resumed = True
            if start_pos is not None:
                try:
                    result = player.mpv_set_result("pause", False)
                    if isinstance(result, dict) and result.get("error") == "success":
                        resume_result = dict(result)
                except Exception:
                    resume_result = None

        player.apply_playback_intent(intent, _finalize_resolved_resume)
        if should_persist_resumed:
            state.persist_session()
    else:
        player.retire_playback_intents("resume_session")
        intent = player.claim_playback_intent()
        resumed = dict(now)
        resumed["started"] = int(time.time())
        resumed["mode"] = "resume"
        resumed["closed"] = False
        if str(resumed.get("provider") or "").strip().lower() == "rtsp":
            resumed.pop("resume_pos", None)
            resumed["_playback_started_pos"] = 0.0
        elif start_pos is not None:
            try:
                resumed["resume_pos"] = float(start_pos)
                resumed["_playback_started_pos"] = max(0.0, float(start_pos))
            except Exception:
                pass
        else:
            resumed["_playback_started_pos"] = 0.0

        published = False
        with player.MPV_LOCK:
            if player._begin_playback_load(intent):
                try:
                    player._mark_playback_transition()
                    player.note_playback_started(start_pos)
                    stream_url = stream.strip()
                    audio_url = audio.strip() if isinstance(audio, str) and audio.strip() else None
                    http_headers = player._item_http_headers(now)
                    header_kwargs = {"http_headers": http_headers} if http_headers else {}
                    drm_qt = player._drm_qt_enabled()
                    if drm_qt:
                        player._ensure_drm_qt_playback_shell()
                    if not player._load_stream_in_existing_mpv(
                        stream_url,
                        audio_url=audio_url,
                        start_pos=start_pos,
                        **header_kwargs,
                    ) and player.playback_intent_current(intent):
                        # start_mpv reuses a live EGLFS shell. A missing ack
                        # cannot tell us whether that owner already loaded it.
                        if drm_qt and player._qt_shell_running():
                            raise HTTPException(
                                status_code=503, detail="EGLFS shell failed to load stream"
                            )
                        player.start_mpv(
                            stream_url,
                            audio_url=audio_url,
                            start_pos=start_pos,
                            **header_kwargs,
                        )
                    if start_pos is not None and player.playback_intent_current(intent):
                        try:
                            result = player.mpv_set_result("pause", False)
                            if isinstance(result, dict) and result.get("error") == "success":
                                resume_result = dict(result)
                        except Exception:
                            resume_result = None

                    def _publish_resumed() -> None:
                        state.update_session(
                            now_playing=resumed,
                            session_state="playing",
                            pause_reason=None,
                            new_control=True,
                            persist=False,
                        )
                        player._arm_playback_start_watchdog(resumed)

                    published = player.run_if_playback_intent_current(
                        intent, _publish_resumed, mark_published=True
                    )
                except Exception:
                    if (
                        player._drm_qt_enabled()
                        and player.playback_intent_current(intent)
                        and player.has_uncommitted_playback_load()
                    ):
                        # A timed-out load may still run. Queue stop behind it
                        # before releasing the command lock. Keep the closed
                        # session available for the next resume attempt.
                        try:
                            player.stop_mpv(restart_splash=True)
                        finally:
                            player.clear_uncommitted_playback_load(intent)
                    raise
                finally:
                    player._end_playback_load(intent)
        if published:
            state.persist_session()
            # Re-resolved sessions already went through play_item.
            player.maybe_take_over_tv(False, intent=intent)
        else:
            current = state.NOW_PLAYING
            if isinstance(current, dict):
                resumed = current

    return resumed, resume_result


def clear_session() -> None:
    """Reset the session to idle: no current item, no resume position."""
    # Terminal transition: a play still resolving must not republish over the
    # idle session this is establishing.
    prev_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    retired_intent = player.retire_playback_intents("clear_session")
    keep_qt_shell = bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)()) and bool(
        getattr(player, "_idle_qt_shell_enabled", lambda: False)()
    )
    extra_now: dict[str, Any] | None = None
    should_persist_session = False
    with player.MPV_LOCK:
        still_current = not isinstance(retired_intent, int) or player.playback_intent_current(
            retired_intent
        )
        if still_current:
            if player.has_uncommitted_playback_load() or player.is_playing():
                # The public stop wrappers retire intents again, which would
                # invalidate our own clear before the session commit below.
                if not (keep_qt_shell and player.stop_playback_keep_qt_shell()):
                    player.stop_mpv(restart_splash=False)
                player.clear_uncommitted_playback_load(
                    retired_intent if isinstance(retired_intent, int) else None
                )
            latest_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
            if latest_now is not None and latest_now is not prev_now:
                extra_now = latest_now
            def _commit_cleared_session() -> None:
                state.update_session(
                    now_playing=None,
                    session_position=None,
                    session_state="idle",
                    persist=False,
                )

            if isinstance(retired_intent, int):
                should_persist_session = player.run_if_playback_intent_current(
                    retired_intent,
                    _commit_cleared_session,
                )
            else:
                _commit_cleared_session()
                should_persist_session = True
    player.close_postlive_relay_for_item(prev_now, reason="session cleared")
    if extra_now is not None:
        player.close_postlive_relay_for_item(extra_now, reason="session cleared")
    if should_persist_session:
        state.persist_session()
    try:
        state.persist_queue()
    except Exception:
        pass


# Only a confirmed CEC pause authorizes resume. The persisted reason alone
# cannot establish that this connection paused this playback instance.
_CEC_PAUSE_OWNER: tuple[int, int, int, int] | None = None


def _cec_owner(event: CecEvent) -> tuple[int, int, int, int]:
    return event.connection, event.intent, event.control, state.SESSION_PAUSE_REVISION


def _cec_allowed(event: CecEvent) -> bool:
    if event.action == "returned":
        return player._setting_enabled("tv_auto_resume_on_return", False)
    return event.action == "tv_standby" or player._setting_enabled("tv_pause_on_input_change", True)


def _cec_target_current(event: CecEvent) -> bool:
    return (
        player._CEC_EVENTS.current(event)
        and event.control == state.SESSION_CONTROL_REVISION
        and player.playback_intent_current(event.intent)
    )


def apply_cec_event(event: CecEvent) -> None:
    """Serialize mpv control, then publish only to the captured playback.

    Never hold the intent lock across IPC. Stop retires playback *before*
    waiting for MPV_LOCK. A delayed read must not send a command after that,
    and a delayed write must not publish its result over the winning intent.
    """
    if not _cec_target_current(event) or not _cec_allowed(event):
        return
    pause = event.action != "returned"
    with player.MPV_LOCK:
        if not _cec_target_current(event):
            return
        with state.SESSION_LOCK:
            if not isinstance(state.NOW_PLAYING, dict) or state.NOW_PLAYING.get("closed"):
                return
            if pause:
                if state.SESSION_STATE != "playing" or state.SESSION_PAUSE_REASON:
                    return
            elif (
                state.SESSION_STATE != "paused"
                or state.SESSION_PAUSE_REASON not in ("tv_standby", "input_changed")
                or _CEC_PAUSE_OWNER != _cec_owner(event)
            ):
                return
            revision = state.SESSION_PAUSE_REVISION

        if not player.is_playing():
            return
        props = player.mpv_get_many(["pause", "time-pos", "path", "playlist-pos"], fresh=True)
        # Unknown pause state cannot establish who paused the player.
        if props.get("pause") is not (event.action == "returned"):
            return
        if not player.cec_sample_matches_playback(props, state.NOW_PLAYING):
            return
        if (
            not _cec_allowed(event)
            or revision != state.SESSION_PAUSE_REVISION
            or not _cec_target_current(event)
        ):
            return
        result = player.mpv_set_result("pause", pause)
        if not player.cec_control_confirmed(result):
            return

        position = None
        if pause:
            try:
                sampled = float(props.get("time-pos"))
                if math.isfinite(sampled) and sampled >= 0:
                    position = sampled
            except (TypeError, ValueError):
                pass
        now = None
        committed_revision = None
        target = "paused" if pause else "playing"

        def commit() -> None:
            global _CEC_PAUSE_OWNER
            nonlocal now, committed_revision
            with state.SESSION_LOCK:
                if (
                    revision != state.SESSION_PAUSE_REVISION
                    or not player._CEC_EVENTS.current(event, issued=True)
                    or not isinstance(state.NOW_PLAYING, dict)
                ):
                    return
                now = dict(state.NOW_PLAYING)
                patch = {}
                if position is not None:
                    patch["session_position"] = position
                    if event.action == "tv_standby":
                        now["resume_pos"] = position
                        patch["now_playing"] = now
                state.update_session(
                    session_state=target,
                    pause_reason=event.action if pause else None,
                    persist=False,
                    **patch,
                )
                committed_revision = state.SESSION_PAUSE_REVISION
                _CEC_PAUSE_OWNER = _cec_owner(event) if pause else None

        player.run_if_playback_intent_current(event.intent, commit)

    if now is not None:
        state.persist_session()
        if committed_revision == state.SESSION_PAUSE_REVISION and _cec_target_current(event):
            player._cec_notify_timelines(now, target, position)


def _remote_seek_target(
    now: dict, props: dict, position: float | None, delta: int
) -> float | None:
    """Seek only within playable media or the newest decodable live cache."""
    if (
        position is None
        or props.get("seekable") is False
        or player._is_progressive_postlive_item(now)
        or now.get("provider") == "rtsp"
        or now.get("plex_stream_mode") in ("remux", "transcode")
    ):
        return None
    if now.get("is_live") or player._item_looks_like_live_stream(now):
        dvr = player.extract_dvr_status(props.get("demuxer-cache-state"), is_live=True)
        if not dvr or not dvr["seekable"]:
            return None
        return max(dvr["buffer_start"], min(position + delta, dvr["buffer_end"] - 0.5))
    duration = props.get("duration")
    if type(duration) not in (int, float) or not math.isfinite(duration) or position >= duration:
        return None
    return max(0.0, min(position + delta, duration))


def _remote_stop(press: RemotePress, now: dict, position: float | None) -> bool:
    """Caller holds MPV_LOCK. Retire once, never cancel a newer Play during teardown."""
    closed = dict(now, closed=True, closed_at=int(time.time()))
    if now.get("provider") == "rtsp":
        closed.pop("resume_pos", None)
    elif position is not None:
        closed["resume_pos"] = position
    if not player.retire_playback_intent_if_current(press.intent):
        return False
    if not press.matches_session() or not _apply_status_patch_if_unchanged(
        press.intent + 1,
        state.SESSION_STATE,
        now,
        dict(now_playing=closed, session_position=position, session_state="closed", pause_reason=None),
    ):
        return False
    suppress_auto_next(3600 * 24)
    discard_interrupted_playback_state("stop")
    # The public stop wrappers would retire playback a second time.
    if not player.stop_playback_keep_qt_shell():
        player.stop_mpv()
    return True


def apply_cec_remote(press: RemotePress) -> None:
    """Apply a user control only to the sampled playback, never load or wake."""
    action = press.action()
    if not action or not press.fresh():
        return
    with player.MPV_LOCK:
        if (
            not player.playback_intent_current(press.intent)
            or player.playback_any_intent_active()
            or player.has_uncommitted_playback_load()
        ):
            return
        with state.SESSION_LOCK:
            if not press.matches_session():
                return
            now = state.NOW_PLAYING
            paused = state.SESSION_STATE == "paused"
            if action == "stop":
                stop_item = dict(now)
                last_position = now.get("resume_pos")
                if last_position is None:
                    last_position = state.SESSION_POSITION or 0.0
        if not player.is_playing():
            return
        seeking = action in ("seek_back", "seek_forward")
        keys = ["pause", "time-pos", "duration", "path", "playlist-pos", "eof-reached"]
        if seeking:
            keys.extend(["seekable", "demuxer-cache-state"])
        props = player.mpv_get_many(keys, fresh=True)
        if (
            props.get("pause") is not paused
            or props.get("eof-reached") is True
            or not str(props.get("path") or "").strip()
            or not player.cec_sample_matches_playback(props, now)
        ):
            return
        position = props.get("time-pos")
        if type(position) not in (int, float) or not math.isfinite(position) or position < 0:
            position = None
        if seeking:
            target = _remote_seek_target(now, props, position, -10 if action == "seek_back" else 10)
            if target is None:
                return
        elif action in ("play", "pause", "toggle"):
            # An explicit Pause also takes ownership from an automatic TV
            # pause. A subsequent source return must not resume a user pause.
            if action == "play" and not paused:
                return
            target = action == "pause" or (action == "toggle" and not paused)
        elif action != "stop":
            return

        if (
            press.action() != action
            or not player.playback_intent_current(press.intent)
            or not press.matches_session()
            or not press.fresh()
        ):
            return
        if action == "stop":
            if now.get("provider") == "rtsp":
                position = None
            if not _remote_stop(press, now, position):
                return
        else:
            command = player.seek_command(press.seek_revision) if seeking else nullcontext(True)
            with command as current:
                if not current:
                    return
                # set_paused() may initiate TV takeover. Issue only the local
                # command and publish after a confirmed acknowledgement.
                result = player.mpv_set_result("time-pos" if seeking else "pause", target)
                if not player.cec_control_confirmed(result) or press.action() != action:
                    return
                committed_revision = None

                def commit() -> None:
                    nonlocal committed_revision
                    with state.SESSION_LOCK:
                        if not press.matches_session():
                            return
                        if seeking:
                            player.note_playback_seek(target)
                        else:
                            _record_paused(target, persist=False)
                        committed_revision = state.SESSION_PAUSE_REVISION

                player.run_if_playback_intent_current(press.intent, commit)
                if seeking or committed_revision is None:
                    return

    state.persist_session()
    if action == "stop":
        player.close_postlive_relay_for_item(now, reason="session stopped")
        duration = None if player._is_progressive_postlive_item(now) else props.get("duration")
        if stop_item.get("jellyfin_item_id"):
            from .integrations import jellyfin_service

            jellyfin_service.emit_stopped_hint(
                position if position is not None else last_position,
                duration,
                now=stop_item,
                playback_intent=press.intent + 1,
            )
        player.update_history_progress(now, position_sec=position, duration_sec=duration, force=True)
        player._emit_plex_timeline_from_now(
            now, "stopped", position_sec=position, duration_sec=duration
        )
    elif (
        committed_revision == state.SESSION_PAUSE_REVISION
        and player.playback_intent_current(press.intent)
        and press.action() == action
    ):
        player._cec_notify_timelines(now, "paused" if target else "playing", position)


_PAUSE_COMMAND_LOCK = threading.Lock()


def set_paused(
    paused: bool | None = None, *, expected_generation: str | None = None
) -> tuple[dict[str, Any], bool]:
    """Wait out an in-flight restart, then serialize toggles without blocking Stop."""
    with _PAUSE_COMMAND_LOCK:
        with player.MPV_LOCK:
            intent = player.current_playback_intent()
        require_generation(expected_generation)
        target = not bool(player.mpv_get("pause")) if paused is None else bool(paused)
        require_generation(expected_generation)
        if not player.playback_intent_current(intent):
            raise HTTPException(409, "superseded")
        with player.control_dispatch(expected_generation):
            result = player.mpv_set_result("pause", target)
        success = isinstance(result, dict) and result.get("error") == "success"
        now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        if success:
            require_generation(expected_generation)
            if not player.apply_playback_intent(intent, lambda: _record_paused(target, persist=False)):
                raise HTTPException(409, "superseded")
            state.persist_session()
            require_generation(expected_generation)
    # Server timeline I/O must not hold the player lock and delay Stop/Play.
    if success:
        if not target and now and result.get("ack_observed") is not False:
            player.maybe_take_over_tv(False, intent=intent)
        player._emit_plex_timeline_from_now(now, "paused" if target else "playing")
    return result, target


def _record_paused(
    paused: bool,
    *,
    reason: str | None = None,
    persist: bool = True,
) -> None:
    state.update_session(
        session_state="paused" if paused else "playing",
        pause_reason=(reason if reason is not None else "user") if paused else None,
        new_control=True,
        persist=persist,
    )


def mark_paused(paused: bool, *, reason: str | None = None) -> None:
    """Record a user pause/unpause of the current session.

    ``reason`` preserves a pre-existing pause reason across an in-place
    restart (Jellyfin track switches); it defaults to a user pause.
    """
    _record_paused(paused, reason=reason)
    player._emit_plex_timeline_from_now(
        state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None,
        "paused" if paused else "playing",
    )


_MARK_PAUSED_DEFAULT = mark_paused


def update_now_playing(now: dict, *, persist: bool = True) -> None:
    """Refresh the current item's metadata in place — not a transition.

    Used after in-place stream/track changes so NOW_PLAYING writes stay
    behind service commands.
    """
    kwargs = {} if persist else {"persist": False}
    state.set_now_playing(now, **kwargs)


@contextmanager
def track_restart_controls():
    """Wait for in-flight controls without holding the playback ownership locks."""
    with _PAUSE_COMMAND_LOCK, player._SEEK_COMMAND_LOCK:
        yield


def commit_track_switch(
    intent: int, now: dict, *, was_paused: bool = False, pause_reason: str | None = None,
    pause_revision: int | None = None,
) -> None:
    """Publish the verified selection atomically, then persist outside player locks."""
    def publish():
        update_now_playing(now, persist=False)
        if was_paused and state.SESSION_PAUSE_REVISION == pause_revision:
            _record_paused(True, reason=pause_reason, persist=False)

    if not player.apply_playback_intent(intent, publish):
        raise HTTPException(409, "superseded")
    state.persist_session()
    if not player.playback_intent_current(intent):
        raise HTTPException(409, "superseded")
    if was_paused and state.SESSION_STATE == "paused":
        player._emit_plex_timeline_from_now(now, "paused")
        if not player.playback_intent_current(intent):
            raise HTTPException(409, "superseded")


def mark_resumed_now_playing(resumed: dict) -> None:
    """Record a successfully resumed item as the playing session."""
    state.update_session(now_playing=resumed, session_state="playing", pause_reason=None, new_control=True)
    player._emit_plex_timeline_from_now(resumed, "playing")


def stop_current() -> dict[str, Any]:
    """User stop with resume support; always returns to idle visuals.

    Mirrors ``close_current``'s split: the transition core lives here, the
    caller owns response shaping and the Jellyfin stopped hint.
    """
    stopped_intent = player.retire_playback_intents("stop_current")
    suppress_auto_next(3600 * 24)
    discard_interrupted_playback_state("stop")

    timeline_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    pos = None
    dur = None
    preserve_resume = can_preserve_closed_session()
    session_update: dict[str, object] = {
        "session_state": "closed" if preserve_resume else "idle",
    }
    if preserve_resume:
        is_rtsp = (
            isinstance(state.NOW_PLAYING, dict)
            and str(state.NOW_PLAYING.get("provider") or "").strip().lower() == "rtsp"
        )
        with player.MPV_LOCK:
            pos, dur = _sample_active_pos_and_duration(
                state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None,
                is_rtsp=is_rtsp,
                swallow_errors=False,
            )
        try:
            session_update["session_position"] = float(pos) if pos is not None else None
        except Exception:
            session_update["session_position"] = None

    if preserve_resume:
        try:
            if isinstance(state.NOW_PLAYING, dict):
                np = dict(state.NOW_PLAYING)
                if str(np.get("provider") or "").strip().lower() == "rtsp":
                    np.pop("resume_pos", None)
                elif pos is not None:
                    np["resume_pos"] = float(pos)
                np["closed"] = True
                np["closed_at"] = int(time.time())
                session_update["now_playing"] = np
        except Exception:
            pass
    elif getattr(state, "SESSION_STATE", "idle") != "closed":
        session_update["now_playing"] = None
        session_update["session_position"] = None

    state.update_session(**session_update)

    keep_qt_shell = bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)()) and bool(
        getattr(player, "_idle_qt_shell_enabled", lambda: False)()
    )
    stopped_in_place = False
    with player.MPV_LOCK:
        if keep_qt_shell:
            stopped_in_place = bool(stop_keep_shell())
        if not stopped_in_place:
            stop_all()
    player.close_postlive_relay_for_item(timeline_now, reason="session stopped")

    if preserve_resume:
        player.update_history_progress(
            state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None,
            position_sec=pos,
            duration_sec=dur,
            force=True,
        )
        player._emit_plex_timeline_from_now(
            timeline_now,
            "stopped",
            position_sec=pos,
            duration_sec=dur,
        )
        return {
            "preserve_resume": True,
            "position": pos,
            "duration": dur,
            "stopped_in_place": stopped_in_place,
            "stopped_now": (dict(timeline_now) if isinstance(timeline_now, dict) else None),
            "stopped_intent": stopped_intent,
        }

    player._emit_plex_timeline_from_now(
        timeline_now,
        "stopped",
        position_sec=pos,
        duration_sec=dur,
    )
    return {
        "preserve_resume": False,
        "position": pos,
        "duration": dur,
        "stopped_in_place": stopped_in_place,
        "stopped_now": (dict(timeline_now) if isinstance(timeline_now, dict) else None),
        "stopped_intent": stopped_intent,
    }


# --- temporary playback (picture-in-place interruptions with restore) ------
#
# Moved from routes/__init__.py in Phase 3 M4. The stack holds restore frames
# for /play_temporary; completing (or timing out / ending) the top frame
# restores the captured session. routes/__init__.py keeps aliases to the same
# objects for compatibility with existing callers and tests.
#
# Ownership: each frame records the playback intent its temporary clip was
# started under (``intent``). The top frame owns playback only while that
# generation is current; any newer play, Next, resume, Stop, Close or Clear
# claims a newer one, which makes every frame obsolete — the user's later
# command wins and nothing is restored over it. Restore re-claims ownership
# atomically from the frame's own generation, so a command racing the restore
# supersedes it at play_item's checks instead of being overwritten.
#
# A restore puts back only the interrupted media, position and pause state;
# the queue is never part of a frame, so queue edits made meanwhile survive.
# A frame with nothing to restore (started from idle, or ``resume=false``)
# stops its own clip on timeout or cancel; a natural end leaves the normal
# end-of-media policy in charge. A nested frame suspends the outer frame's
# watchdog rather than ending it: the outer deadline keeps counting, and if it
# lapsed meanwhile, completing the inner frame unwinds both and restores the
# outer frame's predecessor directly.

_TEMP_PLAYBACK_LOCK = threading.Lock()
_TEMP_PLAYBACK_STACK: list[dict] = []
_TEMP_WATCHDOG_POLL_SEC = 0.25


def discard_temporary_playback(reason: str) -> int:
    """Discard temporary restore frames after an explicit user stop/close."""
    with _TEMP_PLAYBACK_LOCK:
        count = len(_TEMP_PLAYBACK_STACK)
        _TEMP_PLAYBACK_STACK.clear()
    if count:
        try:
            logger.info("temporary_playback_discarded reason=%s count=%s", reason, count)
        except Exception:
            pass
    return count


def discard_interrupted_playback_state(reason: str) -> None:
    discard_temporary_playback(reason)


def _prune_superseded_temporary_frames_locked(observed_intent: int | None) -> int:
    """Drop every frame once a newer command has taken playback from the top one.

    ``observed_intent`` is read *before* taking the stack lock: the intent lock
    is acquired inside the stack lock elsewhere (peer handoff discards frames
    from inside an intent-owned effect), so it is never taken under this one.
    Generations only grow, so a frame generation older than a value observed
    as current is definitely superseded; an equal or newer one is kept and
    re-examined on the next tick.
    """
    if observed_intent is None or not _TEMP_PLAYBACK_STACK:
        return 0
    top = _TEMP_PLAYBACK_STACK[-1]
    if top.get("completing") or top.get("restoring"):
        return 0
    top_intent = top.get("intent")
    # A pending frame (intent None) has not claimed yet: pruning waits for it.
    if not isinstance(top_intent, int) or top_intent >= observed_intent:
        return 0
    count = len(_TEMP_PLAYBACK_STACK)
    _TEMP_PLAYBACK_STACK.clear()
    return count


def _observed_playback_intent() -> int | None:
    try:
        return int(player.current_playback_intent())
    except Exception:
        return None


def _log_superseded_frames(count: int) -> None:
    if count:
        logger.info("temporary_playback_superseded count=%s", count)


def active_temporary_frame_id() -> str | None:
    """Return the top frame's id once frames obsoleted by newer commands are gone."""
    observed = _observed_playback_intent()
    with _TEMP_PLAYBACK_LOCK:
        pruned = _prune_superseded_temporary_frames_locked(observed)
        top = _TEMP_PLAYBACK_STACK[-1] if _TEMP_PLAYBACK_STACK else None
        # A pending frame has not claimed playback yet; it is not cancellable.
        frame_id = top.get("id") if top is not None and not top.get("pending") else None
    _log_superseded_frames(pruned)
    return frame_id


class TemporaryPlaybackConflictError(RuntimeError):
    """A newer command took playback while a temporary frame was captured."""


def begin_temporary_playback(capture: Callable[[], dict | None], *, resume: bool) -> dict:
    """Capture the interrupted state and claim playback for a temporary clip.

    The capture reads mpv and can be slow, so the claim is a compare-and-claim
    against the generation observed *before* capturing: a command that took
    playback meanwhile makes the snapshot describe the wrong media, and
    claiming over it would undo the user's newer choice, so the request fails.

    Frames that generation already superseded are pruned before the push, so
    an obsolete parent can never be restored later from under the new frame.
    The frame is then pushed as ``pending`` before claiming: claiming moves the
    generation past a live parent's, and a parent watchdog seeing that before
    the push would read it as a newer command and discard the parent.
    """
    observed = player.current_playback_intent()
    snapshot = capture()
    frame = {
        "id": str(uuid.uuid4()),
        "resume": bool(resume),
        "snapshot": snapshot,
        "started_at": time.time(),
        "intent": None,
        "pending": True,
    }
    with _TEMP_PLAYBACK_LOCK:
        pruned = _prune_superseded_temporary_frames_locked(observed)
        _TEMP_PLAYBACK_STACK.append(frame)
    _log_superseded_frames(pruned)
    # retire_playback_intent_if_current moves the generation by exactly one,
    # so on success this frame owns observed + 1.
    claimed = bool(player.retire_playback_intent_if_current(observed))
    with _TEMP_PLAYBACK_LOCK:
        if claimed and frame in _TEMP_PLAYBACK_STACK:
            frame["intent"] = observed + 1
            frame.pop("pending", None)
            return frame
        if frame in _TEMP_PLAYBACK_STACK:
            _TEMP_PLAYBACK_STACK.remove(frame)
    # Not claimed: a newer command owns playback. Claimed but gone: Stop/Close
    # discarded the stack between push and claim and retired generations.
    logger.info("temporary_playback_begin_rejected claimed=%s", claimed)
    raise TemporaryPlaybackConflictError("playback changed while starting temporary playback")


def capture_current_playback_state() -> dict | None:
    if not player.is_playing() or not isinstance(state.NOW_PLAYING, dict):
        return None

    with player.MPV_LOCK:
        props = player.mpv_get_many(["time-pos", "pause"])
    pos = props.get("time-pos")
    paused = bool(props.get("pause"))
    try:
        pos_f = float(pos) if pos is not None else None
    except Exception:
        pos_f = None

    return {
        "now_playing": dict(state.NOW_PLAYING),
        "position": pos_f,
        "paused": paused,
    }


def restore_playback_state(snapshot: dict, *, playback_intent: int | None = None) -> bool:
    """Restore the interrupted media, position and pause state.

    The queue is left as it is now. ``playback_intent`` is the generation the
    caller already owns for this restore; when omitted a fresh one is claimed.
    Returns False when a newer command superseded the restore.
    """
    now = snapshot.get("now_playing") if isinstance(snapshot, dict) else None
    if not isinstance(now, dict):
        return False

    is_rtsp = str(now.get("provider") or "").strip().lower() == "rtsp"
    start_pos = None if is_rtsp else snapshot.get("position")
    iptv_sid = str(now.get("iptv_source_id") or "").strip()
    iptv_cid = str(now.get("iptv_channel_id") or "").strip()
    is_iptv = str(now.get("provider") or "").strip().lower() == "iptv" or bool(
        iptv_sid and iptv_cid
    )
    jellyfin_source = _deferred_jellyfin_resume(now)
    restore_target = jellyfin_source or dict(now)
    if is_iptv:
        restore_target["provider"] = "iptv"
        if iptv_sid and iptv_cid:
            restore_target["iptv_source_id"] = iptv_sid
            restore_target["iptv_channel_id"] = iptv_cid
            if not str(restore_target.get("url") or "").strip():
                restore_target["url"] = f"https://iptv.invalid/{iptv_sid}/{iptv_cid}"
        restore_target["title"] = str(
            restore_target.get("title") or restore_target.get("url") or "IPTV channel"
        )
    intent = player.claim_playback_intent() if playback_intent is None else playback_intent
    try:
        resumed = play_now(
            restore_target,
            use_resolver=not is_iptv and jellyfin_source is None,
            cec=None,
            clear_queue=False,
            mode="temporary_resume",
            start_pos=(float(start_pos) if start_pos is not None else None),
            raise_on_superseded=True,
            playback_intent=intent,
        )
    except player.PlaybackSupersededError:
        logger.info("temporary_restore_superseded stage=load")
        return False

    want_paused = bool(snapshot.get("paused"))

    def _publish_restored() -> None:
        paused = False
        if want_paused:
            try:
                player.mpv_set("pause", True)
                paused = True
            except Exception:
                pass
        state.update_session(
            session_state="paused" if paused else "playing",
            pause_reason="temporary" if paused else None,
            now_playing=resumed,
            persist=False,
        )

    # The load can be superseded after play_item returned: publish only while
    # this restore still owns playback.
    if not player.apply_playback_intent(intent, _publish_restored):
        logger.info("temporary_restore_superseded stage=publish")
        return False
    state.persist_session()
    return True


def _stop_owned_temporary_clip(intent: int) -> bool:
    """Stop a temporary clip that has nothing to restore, if it still owns playback."""
    stopped_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    keep_qt_shell = bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)()) and bool(
        getattr(player, "_idle_qt_shell_enabled", lambda: False)()
    )

    def finish() -> None:
        # Back to idle like Stop: the autoplay worker must not start queued
        # items the user had not started before the interruption.
        suppress_auto_next(3600 * 24)
        # Process adapters only: this callback runs under the intent lock, so
        # nothing here may claim or retire a generation.
        stopped_in_place = keep_qt_shell and bool(player.stop_playback_keep_qt_shell())
        if not stopped_in_place:
            player.stop_mpv()
        state.update_session(
            now_playing=None,
            session_position=None,
            session_state="idle",
            pause_reason=None,
            persist=False,
        )

    with player.MPV_LOCK:
        completed = player.finish_playback_intent(intent, finish)
    if not completed:
        logger.info("temporary_stop_skipped reason=playback_changed")
        return False
    state.persist_session()
    try:
        player.close_postlive_relay_for_item(stopped_now, reason="temporary playback ended")
    except Exception:
        pass
    return True


def _temporary_frame_expired(frame: dict, now_ts: float) -> bool:
    deadline = frame.get("deadline")
    return isinstance(deadline, (int, float)) and now_ts >= float(deadline)


def _frame_has_restore_target(frame: dict) -> bool:
    snapshot = frame.get("snapshot")
    return bool(
        frame.get("resume")
        and isinstance(snapshot, dict)
        and isinstance(snapshot.get("now_playing"), dict)
    )


def temporary_restore_pending(*, blocking: bool = True) -> bool:
    """Treat a busy restore stack as pending when the caller cannot wait."""
    if not _TEMP_PLAYBACK_LOCK.acquire(blocking=blocking):
        return True
    try:
        return bool(_TEMP_PLAYBACK_STACK and _frame_has_restore_target(_TEMP_PLAYBACK_STACK[-1]))
    finally:
        _TEMP_PLAYBACK_LOCK.release()


def complete_temporary_playback(frame_id: str, reason: str) -> bool:
    with _TEMP_PLAYBACK_LOCK:
        if not _TEMP_PLAYBACK_STACK:
            return False
        frame = _TEMP_PLAYBACK_STACK[-1]
        if frame.get("id") != frame_id or frame.get("completing"):
            return False
        # One completer per frame: cancel, the watchdog and natural end race.
        frame["completing"] = True
        frame_intent = frame.get("intent")

    if "intent" in frame and not isinstance(frame_intent, int):
        return False  # pending: never claimed playback, so nothing to complete
    if isinstance(frame_intent, int):
        # Compare-and-claim: retiring the clip's own generation succeeds only
        # while no newer command owns playback, and the generation it moves to
        # is the one this restore owns. A command that lands afterwards claims
        # a newer one and supersedes the restore.
        owned = bool(player.retire_playback_intent_if_current(frame_intent))
        restore_intent = frame_intent + 1
    else:  # frames created before ownership tracking
        owned = True
        restore_intent = player.claim_playback_intent()

    if not owned:
        with _TEMP_PLAYBACK_LOCK:
            if frame in _TEMP_PLAYBACK_STACK:
                # This frame and every frame it interrupted are obsolete; a
                # newer temporary frame pushed above it keeps its own state.
                del _TEMP_PLAYBACK_STACK[: _TEMP_PLAYBACK_STACK.index(frame) + 1]
        logger.info("temporary_playback_superseded frame_id=%s reason=%s", frame_id, reason)
        return False

    new_top: dict | None = None
    with _TEMP_PLAYBACK_LOCK:
        if frame not in _TEMP_PLAYBACK_STACK:
            # Stop/Close discarded the stack and retired the generation first.
            return False
        index = _TEMP_PLAYBACK_STACK.index(frame)
        del _TEMP_PLAYBACK_STACK[index]
        target = frame
        if index == len(_TEMP_PLAYBACK_STACK):
            now_ts = time.time()
            while (
                _TEMP_PLAYBACK_STACK
                and not _TEMP_PLAYBACK_STACK[-1].get("completing")
                and _temporary_frame_expired(_TEMP_PLAYBACK_STACK[-1], now_ts)
            ):
                target = _TEMP_PLAYBACK_STACK.pop()
            if _TEMP_PLAYBACK_STACK:
                # Ownership returns to the interrupted temporary clip, under
                # the generation that restores it.
                new_top = _TEMP_PLAYBACK_STACK[-1]
                new_top["intent"] = restore_intent
                new_top["restoring"] = True

    try:
        if _frame_has_restore_target(target):
            return bool(restore_playback_state(target["snapshot"], playback_intent=restore_intent))
        if reason == "ended":
            # The clip already finished; end-of-media policy owns the surface.
            return True
        return _stop_owned_temporary_clip(restore_intent)
    except Exception as e:
        logger.warning("temporary_restore_failed frame_id=%s error=%s", frame_id, e)
        return False
    finally:
        if new_top is not None:
            with _TEMP_PLAYBACK_LOCK:
                new_top.pop("restoring", None)


def complete_temporary_playback_on_natural_end() -> bool:
    """Restore the interrupted media when the owning temporary clip ends.

    Called before the end-of-media policy so a natural end of a temporary clip
    returns to what it interrupted instead of advancing the queue under it.
    """
    observed = _observed_playback_intent()
    with _TEMP_PLAYBACK_LOCK:
        pruned = _prune_superseded_temporary_frames_locked(observed)
        top = _TEMP_PLAYBACK_STACK[-1] if _TEMP_PLAYBACK_STACK else None
        frame_id = None
        if (
            top is not None
            and not top.get("completing")
            and not top.get("restoring")
            and top.get("intent") == observed
            and _frame_has_restore_target(top)
        ):
            frame_id = top.get("id")
    _log_superseded_frames(pruned)
    if not frame_id:
        return False
    return complete_temporary_playback(str(frame_id), reason="ended")


def temporary_watchdog(frame_id: str, timeout_sec: float | None) -> None:
    started = time.time()
    with _TEMP_PLAYBACK_LOCK:
        frame = next((f for f in _TEMP_PLAYBACK_STACK if f.get("id") == frame_id), None)
        if frame is None:
            return
        if timeout_sec is not None:
            frame["deadline"] = started + float(timeout_sec)
    while True:
        time.sleep(_TEMP_WATCHDOG_POLL_SEC)
        observed = _observed_playback_intent()
        with _TEMP_PLAYBACK_LOCK:
            pruned = _prune_superseded_temporary_frames_locked(observed)
            if frame not in _TEMP_PLAYBACK_STACK:
                done = True
            else:
                done = False
                # A nested frame suspends this one; its deadline keeps
                # counting and is applied when the nested frame completes.
                owns = (
                    _TEMP_PLAYBACK_STACK[-1] is frame
                    and not frame.get("completing")
                    and not frame.get("restoring")
                )
                expired = _temporary_frame_expired(frame, time.time())
        _log_superseded_frames(pruned)
        if done:
            return
        if not owns:
            continue
        if expired:
            complete_temporary_playback(frame_id, reason="timeout")
            continue
        if not player.is_playing():
            complete_temporary_playback(frame_id, reason="ended")


def _playback_intent_still_current(intent: int) -> bool:
    current = getattr(player, "playback_intent_current", None)
    if current is None:
        return True
    return bool(current(intent))


def _observe_live_session(
    live_sess: str, live_now: object, playing: bool, paused: bool
) -> tuple[str, object, bool, bool]:
    """Describe the live session without trusting a superseded player sample."""
    normalized = str(live_sess or "idle").strip().lower()
    if normalized in ("closed", "idle"):
        return live_sess, live_now, False, False
    if normalized == "paused" and isinstance(live_now, dict):
        return live_sess, live_now, True, True
    if normalized == "playing" and isinstance(live_now, dict):
        return live_sess, live_now, True, False
    return live_sess, live_now, playing, paused


def _apply_status_patch_if_unchanged(
    sample_intent: int, live_sess: str, live_now: object, session_patch: dict[str, object]
) -> bool:
    """Write a status-derived patch only over the session it was derived from.

    Close/Stop/Clear retire the generation before writing the session, so
    checking the generation under the intent lock orders this write strictly
    before theirs or skips it. The session comparison covers pause/resume,
    which change the session without claiming a generation.
    """
    applied = False

    def _write() -> None:
        nonlocal applied
        with state.SESSION_LOCK:
            if state.SESSION_STATE != live_sess or state.NOW_PLAYING is not live_now:
                return
            state.update_session(**session_patch, persist=False)
            applied = True

    run_if_current = getattr(player, "run_if_playback_intent_current", None)
    if run_if_current is None:
        _write()
    else:
        run_if_current(sample_intent, _write)
    return applied


def reconcile_status_session(
    *,
    sess: str,
    playing: bool,
    paused: bool,
    explicit_stop_hold: bool = False,
    natural_idle_hold: bool = False,
    has_queue: bool = False,
    sample_intent: int | None = None,
) -> tuple[str, object, bool, bool]:
    """Reconcile stale session state on status read when no playback transition is active.

    ``sample_intent`` is the playback generation the caller captured *before*
    sampling ``sess``/``playing``/``paused``. When given, the sample is only
    trusted while that generation and the sampled session state are still
    live: a Close, Stop, Clear, resume or new play that landed while the
    caller was waiting on the player owns the session, so a pre-transition
    "playing" sample must not be written over it. The write itself is a
    compare-and-set against the same generation and the session it read.
    """
    mpv_lock = getattr(player, "MPV_LOCK", None)
    acquired = mpv_lock.acquire(blocking=False) if mpv_lock is not None else True
    if not acquired:
        live_sess = getattr(state, "SESSION_STATE", sess)
        now_playing = state.NOW_PLAYING
        if not playing and live_sess == "paused" and isinstance(now_playing, dict):
            playing = True
            paused = True
        elif (
            not playing
            and live_sess not in ("closed",)
            and bool(getattr(player, "startup_session_restore_pending", lambda: False)())
        ):
            paused = live_sess == "paused"
        return live_sess, now_playing, playing, paused

    should_persist = False
    try:
        live_sess = getattr(state, "SESSION_STATE", sess)
        live_now = state.NOW_PLAYING
        intent_loading = bool(getattr(player, "playback_any_intent_loading", lambda: False)())
        manual_transition = bool(getattr(player, "playback_transitioning", lambda: False)())
        queue_handoff_transition = (
            (live_sess in ("playing", "paused")) or isinstance(live_now, dict)
        ) and bool(getattr(player, "auto_next_transitioning", lambda: False)())
        if sample_intent is not None and (
            live_sess != sess or not _playback_intent_still_current(sample_intent)
        ):
            # The sample predates a newer transition. Report the live session
            # observationally and write nothing.
            return _observe_live_session(live_sess, live_now, playing, paused)
        if not playing and player.drm_qt_waiting_for_recovery():
            # Keep the session and pause state the supervisor will restore.
            return _observe_live_session(live_sess, live_now, playing, paused)
        if intent_loading or manual_transition or queue_handoff_transition:
            if not playing and live_sess == "paused" and isinstance(live_now, dict):
                playing = True
                paused = True
            elif (
                not playing
                and live_sess not in ("closed",)
                and bool(getattr(player, "startup_session_restore_pending", lambda: False)())
            ):
                paused = live_sess == "paused"
            return live_sess, live_now, playing, paused

        sess = live_sess
        if not playing:
            hold_suppresses_playing = (
                (explicit_stop_hold and str(sess or "idle").strip().lower() == "closed")
                or (
                    explicit_stop_hold
                    and (not isinstance(live_now, dict))
                    and (not has_queue)
                    and str(sess or "idle").strip().lower() in ("idle", "closed")
                )
                or (
                    natural_idle_hold
                    and (not isinstance(live_now, dict))
                    and (not has_queue)
                    and str(sess or "idle").strip().lower() in ("idle", "closed")
                )
            )
            if not hold_suppresses_playing and bool(player.is_playing()):
                playing = True
                paused = sess == "paused"

        if playing:
            sess = "paused" if paused else "playing"
        elif sess not in ("closed",):
            if bool(getattr(player, "startup_session_restore_pending", lambda: False)()):
                paused = sess == "paused"
            elif sess == "paused" and isinstance(state.NOW_PLAYING, dict):
                playing = True
                paused = True
            elif (
                sess == "playing"
                and isinstance(state.NOW_PLAYING, dict)
                and not (
                    bool(getattr(player, "native_qt_playback_explicitly_ended", lambda: False)())
                    and bool(
                        getattr(player, "_runtime_gap_completion_plausible", lambda _n: False)(
                            state.NOW_PLAYING
                        )
                    )
                )
                and (
                    str(state.NOW_PLAYING.get("provider") or "").strip().lower() == "iptv"
                    or player._item_looks_like_live_stream(state.NOW_PLAYING)
                )
            ):
                pass
            else:
                native_active = False
                try:
                    native_active = isinstance(state.NOW_PLAYING, dict) and bool(
                        getattr(player, "_qt_runtime_active", lambda **_: False)(
                            require_active_session=False
                        )
                    )
                except Exception:
                    native_active = False
                if native_active and isinstance(state.NOW_PLAYING, dict):
                    sess = "playing"
                else:
                    sess = "idle"

        session_patch: dict[str, object] = {}
        if sess != live_sess:
            session_patch["session_state"] = sess

        now_playing = state.NOW_PLAYING
        if (
            (not playing)
            and sess != "closed"
            and isinstance(now_playing, dict)
            and bool(now_playing.get("closed"))
        ):
            now_playing = None
            session_patch["now_playing"] = None

        if session_patch:
            try:
                if sample_intent is None:
                    state.update_session(**session_patch, persist=False)
                    should_persist = True
                else:
                    should_persist = _apply_status_patch_if_unchanged(
                        sample_intent, live_sess, live_now, session_patch
                    )
                    if not should_persist:
                        return _observe_live_session(
                            getattr(state, "SESSION_STATE", live_sess),
                            state.NOW_PLAYING,
                            playing,
                            paused,
                        )
            except Exception:
                pass
    finally:
        if mpv_lock is not None:
            mpv_lock.release()
    if should_persist:
        try:
            state.persist_session()
        except Exception:
            pass
    return sess, now_playing, playing, paused
