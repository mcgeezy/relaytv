# SPDX-License-Identifier: GPL-3.0-only
"""Latest playback intent wins (F01).

Resolving takes seconds and deliberately runs outside MPV_LOCK, so a newer Play
can supersede a slow older one. Nothing tracked *which* play was still wanted,
so whichever resolve finished last won: a Play issued during a slow resolve
could be overwritten by the older one, and a Stop issued during a resolve was
undone the moment that resolve completed.
"""

import inspect
import threading
import time

import pytest
from fastapi.testclient import TestClient

from relaytv_app import player, state
from relaytv_app import routes
from relaytv_app.main import create_app


@pytest.fixture(autouse=True)
def _isolated_playback(monkeypatch):
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(state, "QUEUE", [], raising=False)
    monkeypatch.setattr(
        state, "set_now_playing", lambda value: setattr(state, "NOW_PLAYING", value)
    )
    monkeypatch.setattr(
        state, "set_session_state", lambda value: setattr(state, "SESSION_STATE", value)
    )
    monkeypatch.setattr(state, "set_pause_reason", lambda value: None)
    monkeypatch.setattr(state, "set_session_position", lambda value: None)

    def _update_session(**values):
        if "now_playing" in values:
            state.NOW_PLAYING = values["now_playing"]
        if "session_state" in values:
            state.SESSION_STATE = values["session_state"]
        return True

    monkeypatch.setattr(state, "update_session", _update_session)
    monkeypatch.setattr(state, "persist_queue", lambda: True)
    monkeypatch.setattr(state, "update_history_progress", lambda *a, **k: None, raising=False)
    routes.playback_service._PRESERVE_CLAIMS.clear()
    routes.playback_service._PRESERVE_COMMITTED.clear()
    yield
    routes.playback_service._PRESERVE_CLAIMS.clear()
    routes.playback_service._PRESERVE_COMMITTED.clear()


@pytest.fixture
def harness(monkeypatch):
    """Wire play_item onto fakes, with a resolver we can block on demand."""
    loaded: list[str] = []
    history: list[dict] = []
    watchdogs: list[dict] = []
    gate = threading.Event()
    resolving = threading.Event()

    class _Result:
        stream = "https://cdn.test/stream.m3u8"
        audio = None
        live_status = ""
        ytdl_format = ""
        ytdlp_args = ()

    def _slow_resolve(url):
        resolving.set()
        gate.wait(10.0)
        return _Result()

    monkeypatch.setattr(player, "resolve_streams", _slow_resolve)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **k: None)
    monkeypatch.setattr(player, "_wait_for_resolved_media_availability", lambda item: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda now: history.append(now))
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda now: watchdogs.append(now))
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **k: None)
    monkeypatch.setattr(
        player, "_load_stream_in_existing_mpv", lambda *a, **k: loaded.append(a[0]) or True
    )
    monkeypatch.setattr(player, "start_mpv", lambda *a, **k: loaded.append(a[0]))
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "note_playback_started", lambda pos: None)
    monkeypatch.setattr(
        player,
        "_resolved_playback_source",
        lambda item, raw, result: (result.stream, None, None, None),
    )
    monkeypatch.setattr(player, "_fresh_prefetched_stream", lambda item: None)
    monkeypatch.setattr(player, "_providers_forced_to_resolve", lambda: {"youtube"})

    return {
        "loaded": loaded,
        "history": history,
        "watchdogs": watchdogs,
        "gate": gate,
        "resolving": resolving,
    }


def _play_in_thread(url, results, errors):
    def _run():
        try:
            results.append(
                player.play_item(url, use_resolver=True, cec=False, clear_queue=False, mode="test")
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced by the caller
            errors.append(exc)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread


# --- the primitives ----------------------------------------------------------


@pytest.mark.parametrize("clear_queue", [False, True])
def test_queue_play_superseded_during_resolution(harness, monkeypatch, clear_queue):
    monkeypatch.setattr(
        state,
        "QUEUE",
        state._RevisionedQueue(
            [
                {"url": "https://youtu.be/slow", "title": "Selected"},
            ]
        ),
    )
    selected_id = state.queue_item_id(state.QUEUE[0])
    monkeypatch.setattr(state, "persist_queue_payload", lambda payload: True)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda **kw: None)
    monkeypatch.setattr(routes, "_ensure_notification_surface", lambda **kw: None)
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kw: None)
    monkeypatch.setattr(routes, "_ui_event_push_queue", lambda *a, **kw: None)
    client = TestClient(create_app(testing=True))
    responses = []
    worker = threading.Thread(
        target=lambda: responses.append(
            client.post(
                "/queue/play",
                json={"queue_id": selected_id},
            )
        ),
        daemon=True,
    )
    worker.start()
    try:
        assert harness["resolving"].wait(5)
        assert client.post("/close").status_code == 200
        if clear_queue:
            assert client.post("/clear").status_code == 200
    finally:
        harness["gate"].set()
        worker.join(5)
    assert not worker.is_alive()
    assert responses and responses[0].status_code == 409
    assert "superseded" in responses[0].json()["detail"]
    assert harness["loaded"] == []
    assert [state.queue_item_id(item) for item in state.QUEUE] == (
        [] if clear_queue else [selected_id]
    )


def test_strict_play_still_loads_when_not_superseded(harness):
    harness["gate"].set()
    result = player.play_item(
        {"url": "https://youtu.be/normal"},
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="queue_play",
        raise_on_superseded=True,
    )
    assert result["url"] == "https://youtu.be/normal"
    assert len(harness["loaded"]) == 1


def test_handoff_teardown_serializes_with_a_new_play_claim(monkeypatch):
    from relaytv_app import playback_service

    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.com/a"})
    intent = player.claim_playback_intent()
    entered, release, claiming, claimed = (threading.Event() for _ in range(4))
    results = []

    def stop(**kwargs):
        entered.set()
        assert release.wait(5)

    def claim():
        claiming.set()
        player.claim_playback_intent()
        claimed.set()

    monkeypatch.setattr(player, "stop_mpv", stop)
    finisher = threading.Thread(
        target=lambda: results.append(
            playback_service.complete_peer_handoff(
                {"playback_intent": intent},
                idle_surface_enabled=False,
            )
        ),
        daemon=True,
    )
    newcomer = threading.Thread(target=claim, daemon=True)
    finisher.start()
    try:
        assert entered.wait(5)
        newcomer.start()
        assert claiming.wait(5)
        assert not claimed.wait(0.05), "new playback claimed ownership during old-session teardown"
    finally:
        release.set()
        finisher.join(5)
        if newcomer.ident is not None:
            newcomer.join(5)
    assert not finisher.is_alive() and not newcomer.is_alive()
    assert results == [True]
    assert claimed.is_set()


def test_handoff_snapshot_rejects_generation_change_during_position_read(monkeypatch):
    from relaytv_app import playback_service

    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.com/a"})
    monkeypatch.setattr(player, "is_playing", lambda: True)
    entered, release = threading.Event(), threading.Event()

    def get(prop):
        entered.set()
        assert release.wait(5)
        return 10

    monkeypatch.setattr(player, "mpv_get", get)
    results = []
    worker = threading.Thread(
        target=lambda: results.append(playback_service.handoff_snapshot()), daemon=True
    )
    worker.start()
    try:
        assert entered.wait(5)
        player.claim_playback_intent()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert results == [None]


def test_claiming_supersedes_the_previous_intent() -> None:
    first = player.claim_playback_intent()
    assert player.playback_intent_current(first) is True

    second = player.claim_playback_intent()
    assert second > first
    assert player.playback_intent_current(second) is True
    assert player.playback_intent_current(first) is False


def test_retiring_invalidates_every_outstanding_intent() -> None:
    intent = player.claim_playback_intent()
    player.retire_playback_intents("test")
    assert player.playback_intent_current(intent) is False


# --- the races ---------------------------------------------------------------


def test_stop_during_resolve_prevents_load_and_publish(harness) -> None:
    """The audited symptom: playback restarting seconds after Stop."""
    results: list[dict] = []
    errors: list[BaseException] = []
    thread = _play_in_thread("https://youtu.be/slow", results, errors)

    assert harness["resolving"].wait(5.0), "resolver never started"
    player.retire_playback_intents("stop")
    harness["gate"].set()
    thread.join(timeout=10.0)

    assert not errors, errors
    assert not thread.is_alive()
    assert harness["loaded"] == [], "a retired play loaded media into mpv"
    assert harness["history"] == [], "a retired play wrote history"
    assert harness["watchdogs"] == [], "a retired play armed the watchdog"
    assert state.NOW_PLAYING is None
    assert state.SESSION_STATE == "idle"


def test_stop_at_final_publish_boundary_wins(harness, monkeypatch) -> None:
    """Retirement and final session publication are one ordered decision.

    A check immediately before history insertion leaves Stop free to clear the
    session while the old play is publishing, after which that old play can set
    the session back to playing. Block inside history insertion to exercise the
    exact boundary deterministically.
    """
    publish_entered = threading.Event()
    release_publish = threading.Event()
    stop_started = threading.Event()
    stop_done = threading.Event()
    results: list[dict] = []
    errors: list[BaseException] = []

    def _blocked_history(now):
        publish_entered.set()
        assert release_publish.wait(5.0)

    def _stop() -> None:
        stop_started.set()
        player.retire_playback_intents("stop-at-publish")
        state.update_session(now_playing=None, session_state="idle")
        stop_done.set()

    monkeypatch.setattr(player, "_add_history_entry", _blocked_history)
    harness["gate"].set()
    play_thread = _play_in_thread("https://youtu.be/publish", results, errors)
    assert publish_entered.wait(5.0)

    stop_thread = threading.Thread(target=_stop, daemon=True)
    stop_thread.start()
    assert stop_started.wait(1.0)
    assert not stop_done.wait(0.1), "Stop bypassed an in-progress owned publication"

    release_publish.set()
    play_thread.join(timeout=5.0)
    stop_thread.join(timeout=5.0)

    assert not errors, errors
    assert not play_thread.is_alive()
    assert not stop_thread.is_alive()
    assert state.NOW_PLAYING is None
    assert state.SESSION_STATE == "idle"


def test_newer_play_supersedes_a_slower_older_one(harness) -> None:
    results: list[dict] = []
    errors: list[BaseException] = []
    thread = _play_in_thread("https://youtu.be/older", results, errors)
    assert harness["resolving"].wait(5.0)

    # A second play claims the intent while the first is still resolving.
    harness["resolving"].clear()
    newer_intent = player.claim_playback_intent()

    harness["gate"].set()
    thread.join(timeout=10.0)

    assert not errors, errors
    assert harness["loaded"] == [], "the older play loaded after being superseded"
    assert player.playback_intent_current(newer_intent) is True
    # The superseded call reports what actually owns playback rather than its
    # own stale intention.
    assert results and not results[0]


def test_newer_play_survives_dismiss_while_sampling(harness, monkeypatch, route_app, tmp_path):
    """Play can claim during mpv IPC; the close must then lose its commit."""
    sampling, release = threading.Event(), threading.Event()
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(state, "SETTINGS", {"idle_dashboard_enabled": True})
    monkeypatch.setattr(state, "SESSION_STATE", "paused")
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.org/previous"})
    monkeypatch.setattr(player, "native_qt_playback_explicitly_ended", lambda: False)
    stops, hints, responses, errors, plays = [], [], [], [], []

    def sample(prop):
        if prop == "time-pos":
            sampling.set()
            release.wait(10)
            return 73

    monkeypatch.setattr(player, "mpv_get", sample)
    monkeypatch.setattr(player, "stop_mpv", lambda **kw: stops.append(kw))
    monkeypatch.setattr(routes, "_jellyfin_emit_stopped_hint", lambda *a, **kw: hints.append(kw))
    monkeypatch.setattr(routes, "_ensure_notification_surface", lambda **kw: None)
    client = TestClient(route_app)
    dismiss = threading.Thread(
        target=lambda: responses.append(client.post("/x11/overlay/dismiss").json()), daemon=True,
    )
    dismiss.start()
    play = None
    try:
        assert sampling.wait(5)
        assert player.MPV_LOCK.locked()
        play = _play_in_thread("https://youtu.be/replacement", plays, errors)
        assert harness["resolving"].wait(5)
        newer = player.current_playback_intent()
        release.set()
        dismiss.join(5)
        assert not dismiss.is_alive()
        assert responses[0]["status"] == "superseded"
        assert not responses[0]["closed_playback"]
        assert state.SESSION_STATE == "paused"
        assert player.playback_intent_current(newer)
        assert stops == hints == []
    finally:
        release.set()
        harness["gate"].set()
        if play:
            play.join(5)
        dismiss.join(5)
    assert not errors and not play.is_alive()
    assert harness["loaded"] == ["https://cdn.test/stream.m3u8"]
    assert state.SESSION_STATE == "playing"
    assert state.NOW_PLAYING["url"].endswith("replacement")


def test_dismiss_retires_slow_play_before_load(harness, monkeypatch, route_app, tmp_path):
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(state, "SETTINGS", {"idle_dashboard_enabled": True})
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
    monkeypatch.setattr(routes, "_ensure_notification_surface", lambda **kw: None)
    errors = []
    play = _play_in_thread("https://youtu.be/slow", [], errors)
    try:
        assert harness["resolving"].wait(5)
        result = TestClient(route_app).post("/x11/overlay/dismiss").json()
        assert result["closed_playback"] and not result["resume_available"]
    finally:
        harness["gate"].set()
        play.join(5)
    assert not errors and not play.is_alive()
    assert harness["loaded"] == []
    assert state.NOW_PLAYING is None and state.SESSION_STATE == "idle"


def test_retired_item_preparation_cannot_clear_the_replacement_queue(harness, monkeypatch) -> None:
    """IPTV preparation used to return into CEC and queue clearing before its first guard."""
    from relaytv_app.integrations import iptv_service

    entered = threading.Event()
    release = threading.Event()
    takeover: list[bool] = []

    def _slow_item(item):
        entered.set()
        release.wait(5.0)
        return dict(item)

    monkeypatch.setattr(iptv_service, "resolve_queue_item", _slow_item)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: True)
    monkeypatch.setattr(player, "tv_on_and_switch", lambda **kw: takeover.append(True))
    monkeypatch.setattr(player, "_our_phys_addr", lambda: "1000")
    monkeypatch.setattr(state, "get_tv_state", lambda: {"active_source_phys_addr": "2000"})

    results: list[dict] = []
    errors: list[BaseException] = []

    def _run():
        try:
            results.append(
                player.play_item(
                    {
                        "url": "https://iptv.invalid/source/channel",
                        "provider": "iptv",
                        "iptv_source_id": "source",
                        "iptv_channel_id": "channel",
                    },
                    use_resolver=False,
                    cec=True,
                    clear_queue=True,
                    mode="test",
                )
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    assert entered.wait(1.0), "IPTV preparation never entered"

    winner = {"url": "https://example.com/newer.mp4", "title": "newer"}
    player.claim_playback_intent()
    state.NOW_PLAYING = winner
    state.QUEUE[:] = [winner]
    release.set()
    thread.join(timeout=5.0)

    assert not errors, errors
    assert not thread.is_alive()
    assert results == [winner]
    assert state.QUEUE == [winner]
    assert takeover == []
    assert harness["loaded"] == []


def test_a_play_that_is_never_superseded_publishes(harness) -> None:
    harness["gate"].set()

    now = player.play_item(
        "https://youtu.be/fine", use_resolver=True, cec=False, clear_queue=False, mode="test"
    )

    assert len(harness["loaded"]) == 1
    assert len(harness["history"]) == 1
    assert len(harness["watchdogs"]) == 1
    assert now["url"] == "https://youtu.be/fine"
    assert state.SESSION_STATE == "playing"


def test_plex_catalog_item_is_resolved_at_playback_time(harness, monkeypatch) -> None:
    from relaytv_app.integrations import plex_service

    harness["gate"].set()
    resolved = []
    timelines = []

    def _resolve(item, *, start_pos=None):
        resolved.append(dict(item))
        return {
            **item,
            "url": "http://127.0.0.1:8787/plex/stream/opaque-stream",
            "plex_stream_mode": "direct",
            "plex_container": "mp4",
        }

    monkeypatch.setattr(plex_service.catalog_service, "resolve_playback_item", _resolve)
    monkeypatch.setattr(
        plex_service,
        "emit_timeline_hint",
        lambda now, **kwargs: timelines.append((dict(now), kwargs)),
    )

    now = player.play_item(
        {
            "url": "https://plex.invalid/item",
            "title": "A Movie",
            "provider": "plex",
            "plex_item_id": "opaque-item",
        },
        use_resolver=False,
        cec=False,
        clear_queue=False,
        mode="plex_play",
    )

    assert resolved[0]["plex_item_id"] == "opaque-item"
    assert harness["loaded"] == ["http://127.0.0.1:8787/plex/stream/opaque-stream"]
    assert now["plex_item_id"] == "opaque-item"
    assert now["plex_stream_mode"] == "direct"
    assert now["plex_container"] == "mp4"
    assert timelines[0][1]["playback_state"] == "playing"


def test_plex_conversion_offset_is_applied_by_server_not_player(
    harness,
    monkeypatch,
) -> None:
    from relaytv_app.integrations import plex_service

    harness["gate"].set()
    loads: list[dict[str, object]] = []

    def _resolve(item, *, start_pos=None):
        assert start_pos == 60.0
        return {
            **item,
            "url": "http://127.0.0.1:8787/plex/stream/opaque-conversion",
            "plex_stream_mode": "transcode",
        }

    monkeypatch.setattr(plex_service.catalog_service, "resolve_playback_item", _resolve)
    monkeypatch.setattr(plex_service, "emit_timeline_hint", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        player,
        "_load_stream_in_existing_mpv",
        lambda stream, **kwargs: loads.append({"stream": stream, **kwargs}) or True,
    )

    now = player.play_item(
        {
            "url": "https://plex.invalid/item",
            "title": "A Movie",
            "provider": "plex",
            "plex_item_id": "opaque-item",
            "duration_sec": 300.0,
        },
        use_resolver=False,
        cec=False,
        clear_queue=False,
        mode="plex_seek",
        start_pos=60.0,
    )

    assert loads == [
        {
            "stream": "http://127.0.0.1:8787/plex/stream/opaque-conversion",
            "audio_url": None,
            "start_pos": None,
        }
    ]
    assert now["_playback_started_pos"] == 60.0


def test_failed_plex_resolution_leaves_existing_queue_and_runtime_untouched(
    harness,
    monkeypatch,
) -> None:
    from relaytv_app.integrations import plex_service
    from relaytv_app.integrations.plex_client import PlexError

    winner = {"url": "https://example.com/keep.mp4", "title": "Keep queued"}
    state.QUEUE[:] = [winner]
    monkeypatch.setattr(
        plex_service.catalog_service,
        "resolve_playback_item",
        lambda _item, **_kwargs: (_ for _ in ()).throw(
            PlexError(
                "plex_media_unavailable",
                "Plex did not return a playable media part",
                status_code=502,
            )
        ),
    )

    with pytest.raises(PlexError):
        player.play_item(
            {
                "url": "https://plex.invalid/item",
                "provider": "plex",
                "plex_item_id": "opaque-item",
            },
            use_resolver=False,
            cec=False,
            clear_queue=True,
            mode="plex_play",
        )

    assert state.QUEUE == [winner]
    assert harness["loaded"] == []
    assert state.NOW_PLAYING is None


def test_plex_stopped_transition_releases_transcode_session(monkeypatch) -> None:
    from relaytv_app.integrations import plex_service

    stopped = []
    stream_id = "opaque-transcode-stream"
    session = object()
    with plex_service._TRANSCODE_LOCK:
        plex_service._TRANSCODE_SESSIONS.clear()
        plex_service._TRANSCODE_SESSIONS[stream_id] = plex_service._TranscodeEntry(
            session=session, session_id="session-1", created_at=time.time()
        )
    monkeypatch.setattr(plex_service, "emit_timeline_hint", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        plex_service.PlexCatalogService,
        "_stop_transcode",
        staticmethod(lambda current, session_id: stopped.append((current, session_id))),
    )

    player._emit_plex_timeline_from_now(
        {
            "provider": "plex",
            "plex_item_id": "opaque-item",
            "stream": f"http://127.0.0.1:8787/plex/stream/{stream_id}",
        },
        "stopped",
    )

    assert stopped == [(session, "session-1")]
    with plex_service._TRANSCODE_LOCK:
        assert stream_id not in plex_service._TRANSCODE_SESSIONS


def test_superseded_plex_play_releases_prepared_transcode_session(
    harness,
    monkeypatch,
) -> None:
    from relaytv_app.integrations import plex_service

    prepared = threading.Event()
    release = threading.Event()
    stopped = []
    results: list[dict] = []
    errors: list[BaseException] = []
    stream_id = "opaque-superseded-transcode"
    stream_url = f"http://127.0.0.1:8787/plex/stream/{stream_id}"
    session = object()
    with plex_service._TRANSCODE_LOCK:
        plex_service._TRANSCODE_SESSIONS.clear()

    def resolve(item, **_kwargs):
        with plex_service._TRANSCODE_LOCK:
            plex_service._TRANSCODE_SESSIONS[stream_id] = plex_service._TranscodeEntry(
                session=session, session_id="session-2", created_at=time.time()
            )
        prepared.set()
        release.wait(5.0)
        return {
            **item,
            "url": stream_url,
            "plex_stream_mode": "transcode",
        }

    monkeypatch.setattr(
        plex_service.catalog_service,
        "resolve_playback_item",
        resolve,
    )
    monkeypatch.setattr(
        plex_service.PlexCatalogService,
        "_stop_transcode",
        staticmethod(lambda current, session_id: stopped.append((current, session_id))),
    )

    def run_play() -> None:
        try:
            results.append(
                player.play_item(
                    {
                        "url": "https://plex.invalid/item",
                        "provider": "plex",
                        "plex_item_id": "opaque-item",
                    },
                    use_resolver=False,
                    cec=False,
                    clear_queue=False,
                    mode="plex_play",
                )
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced by the caller
            errors.append(exc)

    thread = threading.Thread(target=run_play, daemon=True)
    thread.start()
    assert prepared.wait(5.0)
    winner = {"url": "https://example.com/winner.mp4", "title": "winner"}
    player.claim_playback_intent()
    state.NOW_PLAYING = winner
    release.set()
    thread.join(timeout=10.0)

    assert not thread.is_alive()
    assert not errors, errors
    assert results == [winner]
    assert stopped == [(session, "session-2")]
    with plex_service._TRANSCODE_LOCK:
        assert stream_id not in plex_service._TRANSCODE_SESSIONS


def test_superseded_play_reports_the_winner(harness, monkeypatch) -> None:
    results: list[dict] = []
    errors: list[BaseException] = []
    thread = _play_in_thread("https://youtu.be/older", results, errors)
    assert harness["resolving"].wait(5.0)

    winner = {"url": "https://youtu.be/newer", "title": "newer"}
    player.claim_playback_intent()
    state.NOW_PLAYING = winner

    harness["gate"].set()
    thread.join(timeout=10.0)

    assert not errors, errors
    assert results == [winner]


def test_retired_play_closes_the_relay_it_prepared(harness, monkeypatch) -> None:
    """Retired work must release private resources it had already spawned."""
    closed: list[str] = []

    class _PostLiveResult:
        stream = "https://cdn.test/postlive"
        audio = None
        live_status = "post_live"
        ytdl_format = ""
        ytdlp_args = ()

    def _slow_postlive(url):
        harness["resolving"].set()
        harness["gate"].wait(10.0)
        return _PostLiveResult()

    monkeypatch.setattr(player, "resolve_streams", _slow_postlive)
    monkeypatch.setattr(
        player, "_post_live_relay_source", lambda item, result: "http://127.0.0.1:9/relay/tok123"
    )
    monkeypatch.setattr(player, "_relay_token_from_url", lambda url: "tok123")
    monkeypatch.setattr(player, "_clear_prefetched_stream", lambda item: None)
    monkeypatch.setattr(
        player.postlive_relay, "close_session", lambda token, reason: closed.append(token)
    )

    results: list[dict] = []
    errors: list[BaseException] = []
    thread = _play_in_thread("https://youtu.be/postlive", results, errors)
    assert harness["resolving"].wait(5.0)

    player.retire_playback_intents("stop")
    harness["gate"].set()
    thread.join(timeout=10.0)

    assert not errors, errors
    assert closed == ["tok123"], "a retired play left its relay pipeline running"
    assert harness["loaded"] == []


# --- the fix must not serialize playback behind the resolver ------------------


def test_mpv_lock_is_not_held_across_resolution() -> None:
    """A newer intent must be able to supersede a slow older one.

    Widening MPV_LOCK to cover the resolver would make "latest wins" true by
    making everything sequential, at the cost of every play waiting out the
    previous one's resolve.
    """
    source = inspect.getsource(player._play_item_owned)
    lock_at = source.index("with MPV_LOCK:")
    resolve_at = source.index("resolve_streams(raw)")
    assert resolve_at < lock_at, "resolve_streams must run before MPV_LOCK is taken"


def test_terminal_transitions_retire_intents() -> None:
    from relaytv_app import playback_service

    for name in ("stop_all", "stop_keep_shell", "stop_current", "close_current", "clear_session"):
        source = inspect.getsource(getattr(playback_service, name))
        assert "retire_playback_intents" in source, f"{name} does not retire in-flight plays"


def test_stop_mpv_does_not_retire_intents() -> None:
    """start_mpv tears down the previous process before starting the new one.

    Retiring in stop_mpv made every cold start supersede itself: the play that
    had just loaded found it no longer owned the intent, so it published
    nothing — no history, no now_playing, no watchdog. Only a seamless replace
    survived, because that path never calls stop_mpv.

    Found on a device, not by the suite; this is the guard that would have.
    """
    assert "retire_playback_intents" not in inspect.getsource(player.stop_mpv)
    # And the internal restart really does go through it.
    assert "stop_mpv(restart_splash=False)" in inspect.getsource(player.start_mpv)


def test_a_cold_start_publishes(harness, monkeypatch) -> None:
    """The regression, end to end: no seamless replace, so start_mpv runs.

    Fails when stop_mpv retires, because start_mpv's own teardown supersedes
    the play in flight.
    """
    stopped: list[bool] = []

    def _fake_start_mpv(stream, **kwargs):
        # Mirrors the real start_mpv: tear down the previous process first.
        player.stop_mpv(restart_splash=False)
        harness["loaded"].append(stream)

    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *a, **k: False)
    monkeypatch.setattr(player, "start_mpv", _fake_start_mpv)
    monkeypatch.setattr(player, "_stop_qt_shell", lambda *a, **k: stopped.append(True))
    monkeypatch.setattr(player, "_persist_runtime_volume_before_stop", lambda: None)
    monkeypatch.setattr(player, "_reset_mpv_up_next_state", lambda: None)
    monkeypatch.setattr(player, "_set_mpv_process_start_option_active", lambda v: None)
    monkeypatch.setattr(player, "_cleanup_ipc_socket", lambda: None)
    monkeypatch.setattr(player, "MPV_PROC", None, raising=False)
    harness["gate"].set()

    now = player.play_item(
        "https://youtu.be/cold", use_resolver=True, cec=False, clear_queue=False, mode="play_now"
    )

    assert harness["loaded"] == ["https://cdn.test/stream.m3u8"]
    assert now.get("url") == "https://youtu.be/cold", f"cold start published nothing: {now!r}"
    assert len(harness["history"]) == 1, "cold start wrote no history"
    assert len(harness["watchdogs"]) == 1, "cold start armed no watchdog"
    assert state.SESSION_STATE == "playing"


def test_replacing_a_plex_item_reports_it_stopped(harness, monkeypatch) -> None:
    """A user picking something else is a stop for what was on screen.

    Auto-advance reported this itself; a manual replacement never did, so Plex
    kept showing the replaced item as playing long after it was gone.
    """
    emitted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        player,
        "_emit_plex_timeline_from_now",
        lambda now, state_name, **kw: emitted.append(
            (str((now or {}).get("plex_item_id") or (now or {}).get("url") or ""), state_name)
        ),
    )
    monkeypatch.setattr(
        state, "NOW_PLAYING", {"provider": "plex", "plex_item_id": "outgoing"}, raising=False
    )
    harness["gate"].set()

    player.play_item(
        {"url": "https://youtu.be/incoming"},
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="test",
    )

    assert ("outgoing", "stopped") in emitted
    # The replacement is still announced as playing, after the stop.
    assert emitted[-1][1] == "playing"


def test_a_first_play_reports_no_outgoing_stop(harness, monkeypatch) -> None:
    emitted: list[str] = []
    monkeypatch.setattr(
        player,
        "_emit_plex_timeline_from_now",
        lambda now, state_name, **kw: emitted.append(state_name),
    )
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    harness["gate"].set()

    player.play_item(
        {"url": "https://youtu.be/first"},
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="test",
    )

    assert emitted == ["playing"]


def test_jellyfin_startup_tracks_receive_the_owning_playback_intent(harness, monkeypatch):
    from relaytv_app.integrations import jellyfin_service

    calls = []
    monkeypatch.setattr(
        jellyfin_service, "apply_startup_stream_tracks", lambda **kw: calls.append(kw)
    )
    now = player.play_item(
        {
            "url": "https://media.test/movie.mkv",
            "provider": "jellyfin",
            "jellyfin_item_id": "movie",
            "jellyfin_audio_stream_index": 2,
            "jellyfin_subtitle_stream_index": -1,
        },
        use_resolver=False,
        cec=False,
        clear_queue=False,
        mode="play_now",
    )
    assert now["jellyfin_item_id"] == "movie"
    assert calls == [
        {
            "audio_stream_index": 2,
            "subtitle_stream_index": -1,
            "expected_item_id": "movie",
            "playback_intent": player.current_playback_intent(),
        }
    ]


@pytest.mark.parametrize("competing_action", ["stop", "play"])
@pytest.mark.parametrize("boundary", ["position_sample", "stall_detection"])
def test_supervisor_recovery_retires_before_load(
    harness, stalled_qt_playback, monkeypatch, competing_action, boundary
):
    from relaytv_app import playback_service

    entered, release = threading.Event(), threading.Event()
    results, errors, starts = [], [], []

    def blocked_position():
        entered.set()
        assert release.wait(5)
        return 120.0

    def recover():
        try:
            results.append(player._qt_shell_supervisor_tick(now_mono=112.0))
        except BaseException as exc:
            errors.append(exc)

    if boundary == "position_sample":
        monkeypatch.setattr(player, "_current_runtime_position", blocked_position)
    else:
        detect = player._qt_shell_active_video_repair_reason

        def blocked_detection(*a, **kw):
            reason = detect(*a, **kw)
            if reason:
                entered.set()
                assert release.wait(5)
            return reason

        monkeypatch.setattr(player, "_qt_shell_active_video_repair_reason", blocked_detection)
    monkeypatch.setattr(player, "start_mpv", lambda *a, **kw: starts.append(a))
    monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
    monkeypatch.setattr(playback_service, "can_preserve_closed_session", lambda: True)
    assert player._qt_shell_supervisor_tick(now_mono=100.0) is False
    worker = threading.Thread(target=recover, daemon=True)
    worker.start()
    try:
        assert entered.wait(5), "recovery must actually be in flight"
        if competing_action == "stop":
            client = TestClient(create_app(testing=True))
            assert client.post("/stop").status_code == 200
            expected = "closed"
        else:
            player.play_item(
                {"url": "https://example.test/new.mp4"},
                use_resolver=False,
                cec=False,
                clear_queue=False,
                mode="test",
            )
            expected = "playing"
        winner = dict(state.NOW_PLAYING)
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert errors == []
    assert results == [False]
    assert starts == [], "retired recovery loaded its stale item"
    assert state.SESSION_STATE == expected
    assert state.NOW_PLAYING == winner


def test_stop_during_supervisor_start_prevents_stale_publication(stalled_qt_playback, monkeypatch):
    from relaytv_app import playback_service

    entered, release, retired = (threading.Event() for _ in range(3))
    results, errors = [], []
    retire = player.retire_playback_intents

    def tracked_retire(reason=""):
        result = retire(reason)
        retired.set()
        return result

    def blocked_start(*a, **kw):
        entered.set()
        assert release.wait(5)

    def run(effect):
        try:
            results.append(effect())
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(player, "start_mpv", blocked_start)
    monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
    monkeypatch.setattr(player, "retire_playback_intents", tracked_retire)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(playback_service, "can_preserve_closed_session", lambda: True)
    assert player._qt_shell_supervisor_tick(now_mono=100.0) is False
    recovery = threading.Thread(
        target=lambda: run(lambda: player._qt_shell_supervisor_tick(now_mono=112.0)), daemon=True
    )
    recovery.start()
    stopper = threading.Thread(target=lambda: run(playback_service.stop_current), daemon=True)
    try:
        assert entered.wait(5)
        stopper.start()
        assert retired.wait(5), "Stop must retire recovery while start holds MPV_LOCK"
    finally:
        release.set()
        recovery.join(5)
        if stopper.ident is not None:
            stopper.join(5)
    assert not recovery.is_alive() and not stopper.is_alive()
    assert errors == []
    assert False in results
    assert state.SESSION_STATE == "closed"
    assert state.NOW_PLAYING["started"] == 1
    assert state.NOW_PLAYING["closed"] is True


def test_superseded_play_now_rolls_back_preserved_current_when_closed(
    harness,
    monkeypatch,
) -> None:
    queued = {"url": "https://youtu.be/queued", "title": "Queued"}
    current = {"url": "https://youtu.be/current", "title": "Current", "provider": "youtube"}
    toasts: list[dict] = []

    monkeypatch.setattr(state, "NOW_PLAYING", dict(current), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue([dict(queued)]), raising=False)
    monkeypatch.setattr(state, "persist_queue_payload", lambda payload: True)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda prop: 42.0 if prop == "time-pos" else 300.0)
    monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
    monkeypatch.setattr(routes, "_ensure_notification_surface", lambda **kw: None)
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kw: toasts.append(dict(kw)))
    monkeypatch.setattr(routes, "_ui_event_push_queue", lambda *a, **kw: None)
    monkeypatch.setattr(
        player,
        "make_item",
        lambda url, lightweight=False: {"url": url, "title": url, "provider": "youtube"},
    )

    client = TestClient(create_app(testing=True))
    responses = []
    worker = threading.Thread(
        target=lambda: responses.append(
            client.post("/play_now", json={"url": "https://youtu.be/incoming"})
        ),
        daemon=True,
    )
    worker.start()
    try:
        assert harness["resolving"].wait(5.0)
        assert state.QUEUE[0]["url"] == "https://youtu.be/current"
        assert state.QUEUE[0]["_relaytv_interrupt_preserved"] is True
        assert client.post("/close").status_code == 200
    finally:
        harness["gate"].set()
        worker.join(5.0)

    assert not worker.is_alive()
    assert [item["url"] for item in state.QUEUE] == ["https://youtu.be/queued"]
    assert responses and responses[0].status_code == 200
    body = responses[0].json()
    assert body["action"] == "superseded"
    assert body["preserved"] is None
    assert not any("Playing now:" in str(t.get("text") or "") for t in toasts)


def test_overlapping_play_now_requests_do_not_leave_current_item_queued_to_repeat_on_skip(
    harness,
    monkeypatch,
) -> None:
    queued = {"url": "https://youtu.be/upnext", "title": "Actual Next"}
    current = {
        "url": "https://www.youtube.com/watch?v=feiF4mTzfsU",
        "title": "Neil deGrasse Tyson | Hot Ones Game Night",
        "provider": "youtube",
    }
    first_resolving = threading.Event()
    second_resolving = threading.Event()
    release_first = threading.Event()
    release_second = threading.Event()

    class _Result:
        stream = "https://cdn.test/stream.m3u8"
        audio = None
        live_status = ""
        ytdl_format = ""
        ytdlp_args = ()

    def _resolve_by_url(url: str):
        if "other" in url:
            first_resolving.set()
            assert release_first.wait(5.0)
        else:
            second_resolving.set()
            assert release_second.wait(5.0)
        return _Result()

    monkeypatch.setattr(player, "resolve_streams", _resolve_by_url)
    monkeypatch.setattr(state, "NOW_PLAYING", dict(current), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue([dict(queued)]), raising=False)
    monkeypatch.setattr(state, "persist_queue_payload", lambda payload: True)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda prop: 126.6 if prop == "time-pos" else 1421.0)
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kw: None)
    monkeypatch.setattr(routes, "_ui_event_push_queue", lambda *a, **kw: None)
    monkeypatch.setattr(
        player,
        "make_item",
        lambda url, lightweight=False: {"url": url, "title": url, "provider": "youtube"},
    )

    client = TestClient(create_app(testing=True))
    first_resp = []
    second_resp = []
    t1 = threading.Thread(
        target=lambda: first_resp.append(
            client.post("/play_now", json={"url": "https://youtu.be/other"})
        ),
        daemon=True,
    )
    t2 = threading.Thread(
        target=lambda: second_resp.append(
            client.post("/play_now", json={"url": "https://youtu.be/feiF4mTzfsU"})
        ),
        daemon=True,
    )
    t1.start()
    try:
        assert first_resolving.wait(5.0)
        assert state.QUEUE[0]["url"] == current["url"]
        t2.start()
        assert second_resolving.wait(5.0)
    finally:
        release_first.set()
        release_second.set()
        t1.join(5.0)
        if t2.ident is not None:
            t2.join(5.0)

    assert not t1.is_alive() and not t2.is_alive()
    assert state.NOW_PLAYING["url"] == "https://youtu.be/feiF4mTzfsU"
    assert [item["url"] for item in state.QUEUE] == ["https://youtu.be/upnext"]
    assert first_resp[0].status_code == 200
    assert first_resp[0].json()["action"] == "superseded"
    assert second_resp[0].status_code == 200
    assert second_resp[0].json()["action"] == "played"


def test_overlapping_play_now_for_different_items_retains_preserved_original(
    harness,
    monkeypatch,
) -> None:
    queued = {"url": "https://youtu.be/queued", "title": "Queued"}
    current = {"url": "https://youtu.be/original", "title": "Original", "provider": "youtube"}
    first_resolving = threading.Event()
    second_resolving = threading.Event()
    release_first = threading.Event()
    release_second = threading.Event()

    class _Result:
        stream = "https://cdn.test/stream.m3u8"
        audio = None
        live_status = ""
        ytdl_format = ""
        ytdlp_args = ()

    def _resolve_by_url(url: str):
        if "first_choice" in url:
            first_resolving.set()
            assert release_first.wait(5.0)
        else:
            second_resolving.set()
            assert release_second.wait(5.0)
        return _Result()

    monkeypatch.setattr(player, "resolve_streams", _resolve_by_url)
    monkeypatch.setattr(state, "NOW_PLAYING", dict(current), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue([dict(queued)]), raising=False)
    monkeypatch.setattr(state, "persist_queue_payload", lambda payload: True)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda prop: 55.0 if prop == "time-pos" else 600.0)
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kw: None)
    monkeypatch.setattr(routes, "_ui_event_push_queue", lambda *a, **kw: None)
    monkeypatch.setattr(
        player,
        "make_item",
        lambda url, lightweight=False: {"url": url, "title": url, "provider": "youtube"},
    )

    client = TestClient(create_app(testing=True))
    first_resp = []
    second_resp = []
    t1 = threading.Thread(
        target=lambda: first_resp.append(
            client.post("/play_now", json={"url": "https://youtu.be/first_choice"})
        ),
        daemon=True,
    )
    t2 = threading.Thread(
        target=lambda: second_resp.append(
            client.post("/play_now", json={"url": "https://youtu.be/second_choice"})
        ),
        daemon=True,
    )
    t1.start()
    try:
        assert first_resolving.wait(5.0)
        t2.start()
        assert second_resolving.wait(5.0)
    finally:
        release_first.set()
        release_second.set()
        t1.join(5.0)
        if t2.ident is not None:
            t2.join(5.0)

    assert not t1.is_alive() and not t2.is_alive()
    assert state.NOW_PLAYING["url"] == "https://youtu.be/second_choice"
    assert [item["url"] for item in state.QUEUE] == [
        "https://youtu.be/original",
        "https://youtu.be/queued",
    ]
    assert state.QUEUE[0]["_relaytv_interrupt_preserved"] is True
    assert state.QUEUE[0]["resume_pos"] == 55.0
    assert first_resp[0].json()["action"] == "superseded"
    assert second_resp[0].json()["action"] == "played"


@pytest.mark.parametrize("qt", [True, False], ids=["retry", "cold"])
def test_retired_failed_load_cannot_retry_or_start(harness, monkeypatch, qt):
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: qt)
    monkeypatch.setenv("RELAYTV_SEAMLESS_REPLACE_RETRIES", "1")
    monkeypatch.setenv("RELAYTV_SEAMLESS_REPLACE_RETRY_DELAY_SEC", "0.01")

    def fail(*args, **kwargs):
        harness["loaded"].append("attempt")
        entered.set()
        assert release.wait(5)
        return False

    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", fail)
    harness["gate"].set()
    errors = []
    thread = _play_in_thread("https://youtu.be/retired", [], errors)
    try:
        assert entered.wait(2) and player.MPV_LOCK.locked()
        player.retire_playback_intents("stop")
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors
    assert harness["loaded"] == ["attempt"]
    assert not harness["history"]


@pytest.mark.parametrize("qt", [True, False], ids=["retry", "cold"])
def test_stop_does_not_wait_for_retired_plex_cleanup(harness, monkeypatch, qt):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from relaytv_app import playback_service
    from relaytv_app.integrations import plex_service

    loading, fail = threading.Event(), threading.Event()
    stopping, release = threading.Event(), threading.Event()
    stream_id = "retired-plex-transcode"
    stream = f"http://127.0.0.1:8787/plex/stream/{stream_id}"
    calls = []

    def request(method, path, *, query):
        calls.append((path, query))
        stopping.set()
        release.wait(10)

    session = SimpleNamespace(client=SimpleNamespace(request_no_content=request))
    entry = plex_service._TranscodeEntry(session=session, session_id="retired", created_at=time.time())
    monkeypatch.setattr(plex_service, "_TRANSCODE_SESSIONS", {stream_id: entry})
    monkeypatch.setattr(plex_service.catalog_service, "resolve_playback_item",
                        lambda item, **kw: dict(item, url=stream, plex_stream_mode="transcode"))
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: qt)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: False)
    monkeypatch.setattr(playback_service, "stop_all", lambda: None)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0, raising=False)
    monkeypatch.setenv("RELAYTV_SEAMLESS_REPLACE_RETRIES", "1")
    monkeypatch.setenv("RELAYTV_SEAMLESS_REPLACE_RETRY_DELAY_SEC", "0.01")

    def load(*args, **kwargs):
        harness["loaded"].append("attempt")
        loading.set()
        assert fail.wait(5)
        return False

    retired = threading.Event()
    retire = player.retire_playback_intents

    def observe_retirement(reason):
        intent = retire(reason)
        retired.set()
        return intent

    monkeypatch.setattr(player, "retire_playback_intents", observe_retirement)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", load)
    item = {"url": "https://plex.invalid/item", "provider": "plex", "plex_item_id": "item"}
    with ThreadPoolExecutor(2) as pool:
        play = pool.submit(player.play_item, item, use_resolver=False, cec=False,
                           clear_queue=False, mode="plex_play")
        try:
            assert loading.wait(3)
            stop = pool.submit(playback_service.stop_current)
            assert retired.wait(3)
            fail.set()
            assert stopping.wait(3)
            stop.result(timeout=2)
            assert not play.done()
        finally:
            fail.set()
            release.set()
        play.result(timeout=3)
    assert calls == [(plex_service.TRANSCODE_STOP_PATH, {"session": "retired"})]
    assert harness["loaded"] == ["attempt"]
