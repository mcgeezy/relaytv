# SPDX-License-Identifier: GPL-3.0-only
"""A failed Play must leave the published stream's startup timeout intact."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread, current_thread
from unittest.mock import Mock

import pytest

from relaytv_app import playback_service, player, state, youtube_playlist


@pytest.fixture
def stalled(monkeypatch):
    monkeypatch.setenv("RELAYTV_PLAYER_BACKEND", "mpv")
    monkeypatch.setenv("RELAYTV_MODE", "drm")
    monkeypatch.setenv("RELAYTV_MPV_YTDL", "0")
    monkeypatch.setenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC", "0.2")
    proc = Mock(args=["mpv", "--gpu-context=drm"])
    proc.poll.return_value = None
    monkeypatch.setattr(player, "MPV_PROC", proc)
    monkeypatch.setattr(player, "QT_SHELL_PROC", None)
    for attr in ("_PLAYBACK_INTENT", "_PLAYBACK_PUBLISHED_INTENT", "_PLAYBACK_LOAD_STARTED_INTENT"):
        monkeypatch.setattr(player, attr, 123)
    monkeypatch.setattr(player, "_PLAYBACK_ACTIVE_INTENTS", set())
    monkeypatch.setattr(player, "_ACTIVE_PLAY_TARGET_URLS", {})
    monkeypatch.setattr(player, "_PENDING_PLAYBACK_START", None, raising=False)
    monkeypatch.setattr(player, "_PLAYBACK_INFLIGHT_LOAD_INTENT", 0)
    monkeypatch.setattr(player, "_PLAYBACK_TRANSITION_UNTIL", 0)
    monkeypatch.setattr(player, "_NATURAL_IDLE_RESET_UNTIL", 0)
    monkeypatch.setattr(player, "_AUTO_NEXT_TRANSITION", False)
    monkeypatch.setattr(playback_service, "_TEMP_PLAYBACK_STACK", [])
    monkeypatch.setattr(playback_service, "_QUEUE_IMPORT_GENERATION", 0)
    monkeypatch.setattr(player, "_qt_mpv_sample", lambda *_: (None, False))
    monkeypatch.setattr(player, "_our_phys_addr", lambda: "")
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda *_: False)
    monkeypatch.setattr(player, "validate_user_url", lambda url: url)
    monkeypatch.setattr(player, "mpv_command", Mock(return_value={"error": "success"}))
    monkeypatch.setattr(player, "mpv_get", lambda _prop: None)
    monkeypatch.setattr(player, "stop_mpv", Mock())
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", Mock(return_value=True))
    for attr in (
        "_schedule_natural_idle_ensure",
        "_notify_warn_toast",
        "_wait_for_resolved_media_availability",
        "note_playback_started",
        "note_playback_failure_if_no_progress",
        "update_history_progress",
        "_emit_plex_timeline_from_now",
        "_emit_jellyfin_stopped_from_now",
        "_prime_mpv_up_next_from_queue",
        "prefetch_now_playing_metadata",
    ):
        monkeypatch.setattr(player, attr, Mock())
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "SESSION_POSITION", 0)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "QUEUE", [])
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(state, "history_add", Mock())
    monkeypatch.setattr(state, "_persist_session_payload", Mock())
    monkeypatch.setattr(state, "persist_session", Mock())
    monkeypatch.setattr(state, "NOW_PLAYING", {"history_id": "stall", "started": 1, "title": "A"})
    return proc


def _play(title):
    return player.play_item(
        {"url": f"https://example.test/{title}", "title": title},
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="play",
    )


@pytest.mark.parametrize("first", ["play", "resume"])
def test_failed_play_between_publication_and_post_load_work(stalled, monkeypatch, first):
    published, release, ended = Event(), Event(), Event()

    def block_after_publish(*args, **kwargs):
        if not published.is_set():
            published.set()
            assert release.wait(5)

    def resolve(url):
        if url.endswith("/B"):
            raise ValueError("resolver failed")
        return "https://cdn.example/movie.mp4", None

    monkeypatch.setattr(player, "resolve_streams", resolve)
    monkeypatch.setattr(player, "_playback_runtime_started", lambda: False)
    if first == "play":
        monkeypatch.setattr(state, "NOW_PLAYING", None)
        monkeypatch.setattr(state, "SESSION_STATE", "idle")
        monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", block_after_publish)
    else:
        state.NOW_PLAYING.update(url="movie", stream="movie", closed=True)
        monkeypatch.setattr(state, "SESSION_STATE", "closed")
        monkeypatch.setattr(state, "persist_session", block_after_publish)
    natural_end = playback_service.natural_end

    def observe_end(**kwargs):
        result = natural_end(**kwargs)
        ended.set()
        return result

    monkeypatch.setattr(playback_service, "natural_end", observe_end)
    with ThreadPoolExecutor(max_workers=1) as pool:
        if first == "play":
            start = pool.submit(_play, "A")
        else:
            start = pool.submit(playback_service.resume_session)
        try:
            assert published.wait(3)
            assert state.NOW_PLAYING["title"] == "A"
            assert state.NOW_PLAYING["history_id"]
            assert state.SESSION_STATE == "playing"
            with pytest.raises(ValueError, match="resolver failed"):
                _play("B")
            assert player.MPV_PROC is stalled
        finally:
            release.set()
        start.result(timeout=3)
    assert ended.wait(2), "the published item never acquired its startup timeout"
    player.mpv_command.assert_called_once_with(["stop"])
    assert state.SESSION_STATE == "idle" and state.NOW_PLAYING is None


@pytest.mark.parametrize(
    "action", ["none", "resolver_failure", "paused_failure", "replace", "stop", "close", "pause"]
)
def test_watchdog_follows_published_stream(stalled, monkeypatch, action):
    item = state.NOW_PLAYING
    sampled, release, ended = Event(), Event(), Event()
    workers = set()
    outcomes = []
    natural_end = playback_service.natural_end

    def observe_end(**kwargs):
        outcomes.append(natural_end(**kwargs))
        ended.set()

    def check_start():
        workers.add(current_thread())
        sampled.set()
        assert release.wait(3)
        return False

    monkeypatch.setattr(playback_service, "natural_end", observe_end)
    monkeypatch.setattr(player, "_playback_runtime_started", check_start)
    player._arm_playback_start_watchdog(item)
    try:
        assert sampled.wait(3)
        if action in ("resolver_failure", "paused_failure", "replace"):
            resolve = Mock(return_value=("https://cdn.example/stream.mp4", None))
            if action != "replace":
                resolve.side_effect = ValueError("resolver failed")
            monkeypatch.setattr(player, "resolve_streams", resolve)

            if action != "replace":
                if action == "paused_failure":
                    playback_service.mark_paused(True)
                with pytest.raises(ValueError, match="resolver failed"):
                    _play("B")
                if action == "paused_failure":
                    playback_service.mark_paused(False)
                assert state.NOW_PLAYING is item
            else:
                # The seamless successor reuses A's process. Disable B's own
                # timer so that any timeout can only be stale work from A.
                monkeypatch.setenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC", "0")
                assert _play("B")["title"] == "B"
                player._load_stream_in_existing_mpv.assert_called_once()
            assert player.MPV_PROC is stalled and stalled.poll() is None
        elif action == "stop":
            playback_service.stop_current()
        elif action == "close":
            playback_service.close_current(idle_surface_enabled=False, keep_shell_allowed=False)
        elif action == "pause":
            playback_service.mark_paused(True)
    finally:
        release.set()

    if action in ("none", "resolver_failure", "paused_failure"):
        assert ended.wait(2), "stalled item lost its startup watchdog"
        assert outcomes == ["idle"]
        assert not player.playback_transitioning()
        player.mpv_command.assert_called_once_with(["stop"])
        assert state.SESSION_STATE == "idle" and state.NOW_PLAYING is None
    else:
        for worker in list(workers):
            worker.join(timeout=2)
            assert not worker.is_alive()
        assert not outcomes
        assert ["stop"] not in [call.args[0] for call in player.mpv_command.call_args_list]
        if action == "replace":
            assert state.NOW_PLAYING["title"] == "B"


@pytest.mark.parametrize("action", ["extract", "cancel", "clear", "worker", "superseded"])
def test_abandoned_playlist_reservation_restores_pending_watch(stalled, monkeypatch, action):
    imports = youtube_playlist.PlaylistImports()
    extracting, release = Event(), Event()
    url = "https://www.youtube.com/playlist?list=PLreview123"
    watches = []
    start = Thread.start

    def track_start(thread):
        if thread.name == "youtube-playlist-import":
            if action == "worker":
                raise RuntimeError("cannot start worker")
        else:
            watches.append((thread, player._PENDING_PLAYBACK_START))
        start(thread)

    def extract(*args):
        extracting.set()
        assert release.wait(3)
        raise ValueError("playlist unavailable")

    def submit():
        imports.submit(url, "job", Mock(), action="play_now")

    monkeypatch.setattr(youtube_playlist, "extract_playlist", extract)
    monkeypatch.setattr(youtube_playlist.resolver, "validate_user_url", lambda url: url)
    monkeypatch.setattr(player, "_playback_runtime_started", lambda: False)
    monkeypatch.setattr(Thread, "start", track_start)
    player._mark_playback_transition(window_sec=20)
    player._arm_playback_start_watchdog(state.NOW_PLAYING)
    if action == "worker":
        with pytest.raises(RuntimeError, match="cannot start worker"):
            submit()
    else:
        try:
            submit()
            assert extracting.wait(2)
            (worker,) = imports._workers
            if action == "cancel":
                imports.cancel("job")
            elif action == "clear":
                imports.clear_queue()
            elif action == "superseded":
                monkeypatch.setenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC", "0")
                monkeypatch.setattr(player, "resolve_streams", lambda url: (url, None))
                winner = _play("C")
        finally:
            release.set()
        worker.join(2)
        assert not worker.is_alive()
    for watch, _ in watches:
        watch.join(2)
        assert not watch.is_alive()
    if action == "superseded":
        assert state.NOW_PLAYING is winner
        assert len(watches) == 1
        player.mpv_command.assert_not_called()
        return
    assert len(watches) == 2 and watches[0][1] == watches[1][1]
    player.mpv_command.assert_called_once_with(["stop"])
    assert state.SESSION_STATE == "idle" and not player.playback_transitioning()


@pytest.mark.parametrize("action", ["extract", "cancel", "clear", "superseded"])
def test_abandoned_playlist_after_unpublished_load(stalled, monkeypatch, action):
    imports = youtube_playlist.PlaylistImports()
    loading, release, extracting, failed = Event(), Event(), Event(), Event()
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC", "0")

    def load(*args, **kwargs):
        loading.set()
        assert release.wait(4)
        return True

    def extract(*args):
        extracting.set()
        assert failed.wait(4)
        raise ValueError("playlist unavailable")

    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", load)
    monkeypatch.setattr(player, "resolve_streams", lambda url: (url, None))
    monkeypatch.setattr(youtube_playlist, "extract_playlist", extract)
    monkeypatch.setattr(youtube_playlist.resolver, "validate_user_url", lambda url: url)
    lock_held = []
    player.stop_mpv.side_effect = lambda **kw: lock_held.append(imports._lock.locked())
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(_play, "A")
        try:
            assert loading.wait(2)
            imports.submit("https://www.youtube.com/playlist?list=PLreview123", "job", Mock(), action="play_now")
            assert extracting.wait(2)
            (worker,) = imports._workers
            release.set()
            first.result(timeout=2)
            assert player.has_uncommitted_playback_load() and state.NOW_PLAYING is None
            if action == "cancel":
                imports.cancel("job")
            elif action == "clear":
                imports.clear_queue()
            elif action == "superseded":
                winner = _play("C")
        finally:
            release.set()
            failed.set()
        worker.join(2)
        assert not worker.is_alive()
    assert not player.has_uncommitted_playback_load()
    if action == "superseded":
        player.stop_mpv.assert_not_called()
        assert state.NOW_PLAYING is winner
    else:
        player.stop_mpv.assert_called_once_with(restart_splash=True)
        assert lock_held == [False]
        assert state.NOW_PLAYING is None and state.SESSION_STATE == "idle"
