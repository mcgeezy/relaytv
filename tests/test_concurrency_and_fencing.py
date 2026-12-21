# SPDX-License-Identifier: GPL-3.0-only
"""Concurrency, lock-ordering, intent-fencing, worker-lifecycle, and cache tests."""

from __future__ import annotations

import threading
import time

import pytest

from relaytv_app import playback_service, player, postlive_relay, resolver, state
from relaytv_app.integrations import iptv_service, jellyfin_receiver


# ---------------------------------------------------------------------------
# 1. Jellyfin receiver AB-BA lock-order inversion fix
# ---------------------------------------------------------------------------


def test_jellyfin_catalog_cache_ops_do_not_acquire_status_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catalog cache reads/clears must never block on jellyfin_receiver._LOCK."""
    monkeypatch.setattr(jellyfin_receiver, "_CATALOG_CACHE", {}, raising=False)
    monkeypatch.setattr(
        jellyfin_receiver,
        "_CATALOG_CACHE_STATS",
        {
            "catalog_cache_hits": 0,
            "catalog_cache_misses": 0,
            "catalog_cache_clears": 0,
            "catalog_cache_last_cleared_ts": None,
            "catalog_cache_last_cleared_reason": None,
        },
        raising=False,
    )
    jellyfin_receiver._catalog_cache_set("home:u1", {"items": [1]}, ttl_sec=60.0)

    errors: list[BaseException] = []
    results: list[object] = []

    def worker() -> None:
        try:
            results.append(jellyfin_receiver._catalog_cache_get("home:u1"))
            results.append(jellyfin_receiver._catalog_cache_get("missing:key"))
            jellyfin_receiver._mark_catalog_cache_cleared(reason="lock_audit")
            jellyfin_receiver._catalog_cache_clear()
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            errors.append(exc)

    # Hold _LOCK across the entire worker run. With the old AB-BA lock nesting,
    # _catalog_cache_get acquired _CATALOG_CACHE_LOCK and then blocked forever
    # on _LOCK.
    with jellyfin_receiver._LOCK:
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join(timeout=1.5)
        still_blocked = t.is_alive()

    # Wait briefly after releasing _LOCK so any blocked worker drains cleanly.
    if still_blocked:
        t.join(timeout=1.0)
    assert not still_blocked, "_catalog_cache_get / clear blocked waiting for _LOCK"
    assert not errors
    assert results == [{"items": [1]}, None]


def test_jellyfin_status_does_not_hold_status_lock_while_waiting_for_catalog_cache_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """status() must release _LOCK before acquiring _CATALOG_CACHE_LOCK."""
    monkeypatch.setattr(
        jellyfin_receiver, "_with_control_socket_status", lambda out: dict(out)
    )
    monkeypatch.setattr(jellyfin_receiver, "_ATTRIBUTION_STATUS_PROVIDER", None, raising=False)

    real_cache_lock = jellyfin_receiver._CATALOG_CACHE_LOCK
    waiting_for_cache_lock = threading.Event()

    class _ObservedLock:
        def __enter__(self) -> None:
            waiting_for_cache_lock.set()
            real_cache_lock.acquire()

        def __exit__(self, *_exc: object) -> None:
            real_cache_lock.release()

    monkeypatch.setattr(jellyfin_receiver, "_CATALOG_CACHE_LOCK", _ObservedLock())

    status_result: list[dict[str, object]] = []
    status_errors: list[BaseException] = []

    def run_status() -> None:
        try:
            status_result.append(jellyfin_receiver.status())
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            status_errors.append(exc)

    # Hold the underlying catalog cache lock while status() runs. Wait on the
    # deterministic barrier until status() is attempting to acquire
    # _CATALOG_CACHE_LOCK; if status() still held _LOCK there, _LOCK.acquire()
    # below would fail (AB-BA deadlock risk).
    with real_cache_lock:
        t = threading.Thread(target=run_status, daemon=True)
        t.start()
        assert waiting_for_cache_lock.wait(timeout=2.0), (
            "status() never attempted to acquire _CATALOG_CACHE_LOCK"
        )
        lock_acquired = jellyfin_receiver._LOCK.acquire(timeout=0.5)
        if lock_acquired:
            jellyfin_receiver._LOCK.release()

    t.join(timeout=1.5)
    assert not t.is_alive(), "status() thread did not finish after _CATALOG_CACHE_LOCK release"
    assert lock_acquired, "status() held _LOCK while blocked on _CATALOG_CACHE_LOCK (AB-BA risk)"
    assert not status_errors
    assert len(status_result) == 1


def test_jellyfin_catalog_cache_and_status_concurrent_stress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent cache hits/misses/clears and status() calls stay consistent and deadlock-free."""
    monkeypatch.setattr(jellyfin_receiver, "_CATALOG_CACHE", {}, raising=False)
    monkeypatch.setattr(
        jellyfin_receiver,
        "_CATALOG_CACHE_STATS",
        {
            "catalog_cache_hits": 0,
            "catalog_cache_misses": 0,
            "catalog_cache_clears": 0,
            "catalog_cache_last_cleared_ts": None,
            "catalog_cache_last_cleared_reason": None,
        },
        raising=False,
    )
    monkeypatch.setattr(
        jellyfin_receiver, "_with_control_socket_status", lambda out: dict(out)
    )
    monkeypatch.setattr(jellyfin_receiver, "_ATTRIBUTION_STATUS_PROVIDER", None, raising=False)

    errors: list[BaseException] = []
    start_barrier = threading.Barrier(3)

    def cache_worker() -> None:
        try:
            start_barrier.wait(timeout=2.0)
            for i in range(150):
                key = f"k:{i % 10}"
                jellyfin_receiver._catalog_cache_set(key, {"i": i}, ttl_sec=60.0)
                jellyfin_receiver._catalog_cache_get(key)
                jellyfin_receiver._catalog_cache_get(f"miss:{i}")
        except BaseException as exc:
            errors.append(exc)

    def status_worker() -> None:
        try:
            start_barrier.wait(timeout=2.0)
            for _ in range(150):
                snap = jellyfin_receiver.status()
                assert isinstance(snap["catalog_cache_entries"], int)
                assert isinstance(snap["catalog_cache_hits"], int)
                assert isinstance(snap["catalog_cache_misses"], int)
        except BaseException as exc:
            errors.append(exc)

    def clear_worker() -> None:
        try:
            start_barrier.wait(timeout=2.0)
            for _ in range(25):
                jellyfin_receiver.clear_catalog_cache(reason="stress")
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=cache_worker, daemon=True),
        threading.Thread(target=status_worker, daemon=True),
        threading.Thread(target=clear_worker, daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive(), "concurrent Jellyfin cache/status worker deadlocked"

    assert not errors
    final = jellyfin_receiver.status()
    assert final["catalog_cache_clears"] == 25
    assert final["catalog_cache_last_cleared_reason"] == "stress"
    assert isinstance(final["catalog_cache_last_cleared_ts"], int)


# ---------------------------------------------------------------------------
# 2. player.finish_playback_intent serializes peer handoff with stop_current()
# ---------------------------------------------------------------------------


def test_complete_peer_handoff_serializes_with_concurrent_stop_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent stop_current() during peer handoff must preserve 24h auto-next suppression."""
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.com/a"}, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(state, "persist_session", lambda *a, **k: None)
    monkeypatch.setattr(playback_service, "can_preserve_closed_session", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a, **k: None)

    intent = player.claim_playback_intent()
    handoff_in_stop = threading.Event()
    release_handoff = threading.Event()
    stop_started = threading.Event()
    stop_finished = threading.Event()
    handoff_results: list[bool] = []
    errors: list[BaseException] = []
    stop_calls = 0

    def fake_stop_mpv(*_args, **_kwargs) -> None:
        nonlocal stop_calls
        stop_calls += 1
        if stop_calls == 1:
            handoff_in_stop.set()
            release_handoff.wait(timeout=3.0)

    monkeypatch.setattr(player, "stop_mpv", fake_stop_mpv)

    def run_handoff() -> None:
        try:
            handoff_results.append(
                playback_service.complete_peer_handoff(
                    {"playback_intent": intent},
                    idle_surface_enabled=False,
                )
            )
        except BaseException as exc:
            errors.append(exc)

    def run_stop_current() -> None:
        try:
            stop_started.set()
            playback_service.stop_current()
            stop_finished.set()
        except BaseException as exc:
            errors.append(exc)

    handoff_thread = threading.Thread(target=run_handoff, daemon=True)
    stop_thread = threading.Thread(target=run_stop_current, daemon=True)
    try:
        handoff_thread.start()
        assert handoff_in_stop.wait(timeout=2.0), "complete_peer_handoff never entered stop_mpv"
        stop_thread.start()
        assert stop_started.wait(timeout=2.0)
        # stop_current() must block in retire_playback_intents() until
        # complete_peer_handoff finishes clear_auto_next_suppression().
        assert not stop_finished.wait(timeout=0.05)
    finally:
        release_handoff.set()
        handoff_thread.join(timeout=2.0)
        stop_thread.join(timeout=2.0)

    assert not handoff_thread.is_alive()
    assert not stop_thread.is_alive()
    assert not errors
    assert handoff_results == [True]
    assert state.SESSION_STATE == "idle"
    assert state.AUTO_NEXT_SUPPRESS_UNTIL > time.time() + 60.0


def test_finish_playback_intent_rejects_stale_intent_without_running_effect() -> None:
    intent = player.claim_playback_intent()
    player.retire_playback_intents("test_stale")
    called = False

    def effect() -> None:
        nonlocal called
        called = True

    with player.MPV_LOCK:
        assert player.finish_playback_intent(intent, effect) is False
    assert called is False


# ---------------------------------------------------------------------------
# 3. player.restart_current() intent fencing & relay cleanup
# ---------------------------------------------------------------------------


def test_restart_current_cancels_and_aborts_when_superseded_during_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a Stop or new Play arrives during YouTube resolve, restart_current must stand down."""
    old_now = {
        "url": "https://www.youtube.com/watch?v=oldvideo",
        "title": "Old Video",
        "started": 1000,
    }
    new_now = {
        "url": "https://www.youtube.com/watch?v=newvideo",
        "title": "New Video",
        "started": 2000,
    }
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "NOW_PLAYING", dict(old_now), raising=False)
    player.claim_playback_intent()

    resolve_entered = threading.Event()
    release_resolve = threading.Event()
    observed_cancelled: list[bool] = []
    mode_changes: list[tuple[str, object]] = []
    stop_calls: list[str] = []
    play_calls: list[object] = []

    def blocking_resolve(url: str):
        cancel_cb = resolver._current_should_cancel()
        observed_cancelled.append(bool(cancel_cb is not None and cancel_cb()))
        resolve_entered.set()
        release_resolve.wait(timeout=3.0)
        observed_cancelled.append(bool(cancel_cb is not None and cancel_cb()))
        # Even if a resolver ignores cancellation and returns a stream,
        # restart_current must still check intent ownership before teardown.
        return ("https://stream.example/old.mp4", None)

    monkeypatch.setattr(player, "resolve_streams", blocking_resolve)
    monkeypatch.setattr(player, "stop_mpv", lambda *a, **k: stop_calls.append("stop"))
    monkeypatch.setattr(player, "play_item", lambda *a, **k: play_calls.append(a))
    monkeypatch.setattr(
        player.runtime_config,
        "set_value",
        lambda key, val: mode_changes.append((key, val)),
    )

    result_box: list[object] = []

    def run_restart() -> None:
        result_box.append(player.restart_current(apply_mode="drm"))

    t = threading.Thread(target=run_restart, daemon=True)
    try:
        t.start()
        assert resolve_entered.wait(timeout=2.0), "resolve_streams never started"

        # Competing new Play supersedes the old session while resolve is in flight.
        player.claim_playback_intent()
        monkeypatch.setattr(state, "NOW_PLAYING", dict(new_now), raising=False)
        release_resolve.set()
        t.join(timeout=2.0)
    finally:
        release_resolve.set()
        t.join(timeout=2.0)
    assert not t.is_alive()
    assert observed_cancelled == [False, True], (
        "resolve_cancel_scope did not observe superseding intent"
    )
    assert result_box == [None]
    assert stop_calls == [], "superseded restart_current must not call stop_mpv"
    assert play_calls == [], "superseded restart_current must not call play_item"
    assert mode_changes == [], "superseded restart_current must not mutate RELAYTV_VIDEO_MODE"
    assert state.NOW_PLAYING == new_now


def test_restart_current_cleans_up_postlive_relay_when_superseded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-live relay spawned before supersession must be closed when restart aborts."""
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"url": "https://www.youtube.com/watch?v=postlive1", "title": "Post Live", "started": 100},
        raising=False,
    )
    player.claim_playback_intent()

    closed_tokens: list[tuple[str, str]] = []
    stop_calls: list[str] = []
    play_calls: list[object] = []
    mode_changes: list[tuple[str, object]] = []

    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda url: resolver.ResolvedStreams(
            stream=url, transport="mpv_ytdl", live_status="post_live"
        ),
    )

    def spawn_relay_and_supersede(item, result) -> str:
        # Simulate user pressing Stop right as the relay finishes spawning.
        player.retire_playback_intents("user_stop")
        monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)
        monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
        return "http://127.0.0.1:8787/postlive/tok-superseded.mkv"

    monkeypatch.setattr(player, "_post_live_relay_source", spawn_relay_and_supersede)
    monkeypatch.setattr(
        postlive_relay,
        "close_session",
        lambda token, *, reason: closed_tokens.append((token, reason)),
    )
    monkeypatch.setattr(player, "stop_mpv", lambda *a, **k: stop_calls.append("stop"))
    monkeypatch.setattr(player, "play_item", lambda *a, **k: play_calls.append(a))
    monkeypatch.setattr(
        player.runtime_config,
        "set_value",
        lambda key, val: mode_changes.append((key, val)),
    )

    assert player.restart_current(apply_mode="x11") is None
    assert stop_calls == []
    assert play_calls == []
    assert mode_changes == []
    assert len(closed_tokens) == 1
    assert closed_tokens[0][0] == "tok-superseded"


def test_restart_current_handoff_intent_prevents_resurrection_after_stop_mpv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If Stop arrives during stop_mpv(), restart_current must not resurrect playback."""
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"url": "https://example.com/movie.mp4", "title": "Movie", "started": 500},
        raising=False,
    )
    player.claim_playback_intent()

    mode_changes: list[tuple[str, object]] = []
    play_calls: list[dict[str, object]] = []

    def stop_mpv_raced(*_args, **_kwargs) -> None:
        # Concurrent Stop retires intents while stop_mpv is executing.
        player.retire_playback_intents("concurrent_stop")

    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "stop_mpv", stop_mpv_raced)
    monkeypatch.setattr(
        player.runtime_config,
        "set_value",
        lambda key, val: mode_changes.append((key, val)),
    )
    monkeypatch.setattr(
        player,
        "play_item",
        lambda target, **kwargs: play_calls.append({"target": target, **kwargs}) or {"url": target},
    )

    assert player.restart_current(apply_mode="drm") is None
    assert mode_changes == []
    assert play_calls == []


def test_restart_current_preserves_published_postlive_relay_and_skips_splash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """restart_current passes restart_splash=False and keeps relay owned by published handoff."""
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"url": "https://www.youtube.com/watch?v=postlive2", "title": "Post Live 2", "started": 200},
        raising=False,
    )
    player.claim_playback_intent()

    stop_kwargs: list[dict[str, object]] = []
    closed_tokens: list[tuple[str, str]] = []

    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda url: resolver.ResolvedStreams(
            stream=url, transport="mpv_ytdl", live_status="post_live"
        ),
    )
    monkeypatch.setattr(
        player,
        "_post_live_relay_source",
        lambda item, result: "http://127.0.0.1:8787/postlive/tok-published.mkv",
    )
    monkeypatch.setattr(
        postlive_relay,
        "close_session",
        lambda token, *, reason: closed_tokens.append((token, reason)),
    )
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(
        player, "stop_mpv", lambda *a, **kwargs: stop_kwargs.append(dict(kwargs))
    )

    def play_item_publishes_then_raises(target, *, playback_intent=None, **_kwargs):
        monkeypatch.setattr(player, "_PLAYBACK_PUBLISHED_INTENT", playback_intent, raising=False)
        raise player.PlaybackSupersededError("pre_watchdog")

    monkeypatch.setattr(player, "play_item", play_item_publishes_then_raises)

    assert player.restart_current() is None
    assert stop_kwargs == [{"restart_splash": False}]
    assert closed_tokens == [], "must not close relay already owned by published playback"


# ---------------------------------------------------------------------------
# 4a. _qt_shell_fd_diagnostics monotonic throttling
# ---------------------------------------------------------------------------


def test_qt_shell_fd_diagnostics_throttles_proc_scans_per_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated telemetry polls within 5s must reuse cached /proc/<pid>/fd counts."""
    if hasattr(player, "_reset_qt_shell_fd_diagnostics_cache"):
        player._reset_qt_shell_fd_diagnostics_cache()
    clock = [100.0]
    monkeypatch.setattr(player.time, "monotonic", lambda: clock[0])

    listdir_calls: list[str] = []
    fd_lists = [
        ["0", "1", "2"],
        ["0", "1", "2", "3", "4"],
        ["0"],
    ]

    def fake_listdir(path: str) -> list[str]:
        listdir_calls.append(path)
        idx = min(len(listdir_calls) - 1, len(fd_lists) - 1)
        return fd_lists[idx]

    monkeypatch.setattr(player.os, "listdir", fake_listdir)

    first = player._qt_shell_fd_diagnostics(4242)
    assert first["qt_shell_fd_count"] == 3
    # Mutating caller copy must not poison the cache.
    first["qt_shell_fd_count"] = 9999

    for dt in (0.05, 0.75, 2.5, 4.9):
        clock[0] = 100.0 + dt
        cached = player._qt_shell_fd_diagnostics(4242)
        assert cached["qt_shell_fd_count"] == 3

    assert listdir_calls == ["/proc/4242/fd"], (
        "expected a single /proc/<pid>/fd scan within the 5s throttle window"
    )

    # Different PID is scanned independently.
    other = player._qt_shell_fd_diagnostics(5151)
    assert other["qt_shell_fd_count"] == 5
    assert listdir_calls == ["/proc/4242/fd", "/proc/5151/fd"]

    # After TTL expires, PID 4242 is re-scanned.
    clock[0] = 105.1
    refreshed = player._qt_shell_fd_diagnostics(4242)
    assert refreshed["qt_shell_fd_count"] == 1
    assert listdir_calls == ["/proc/4242/fd", "/proc/5151/fd", "/proc/4242/fd"]

    # Swapping os.listdir (e.g. another test monkeypatch) invalidates immediately.
    monkeypatch.setattr(player.os, "listdir", lambda _p: ["0", "1"])
    swapped = player._qt_shell_fd_diagnostics(4242)
    assert swapped["qt_shell_fd_count"] == 2
    if hasattr(player, "_reset_qt_shell_fd_diagnostics_cache"):
        player._reset_qt_shell_fd_diagnostics_cache()


# ---------------------------------------------------------------------------
# 4b. Background worker stop events & stop_background_workers()
# ---------------------------------------------------------------------------


def test_stop_background_workers_wakes_and_joins_all_workers_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop_background_workers() must wake sleeping workers immediately and join them."""
    player.stop_background_workers(timeout=1.0)
    monkeypatch.setenv("RELAYTV_QT_SHELL_SUPERVISOR_INTERVAL", "30")
    monkeypatch.setenv("RELAYTV_QT_AUDIO_WATCHDOG_INTERVAL", "30")
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", True, raising=False)
    monkeypatch.setattr(player, "_playback_runtime_idle_or_ended", lambda: False)
    monkeypatch.setattr(player, "_session_tracker_tick", lambda: None)
    monkeypatch.setattr(player, "_qt_shell_supervisor_tick", lambda: False)
    monkeypatch.setattr(player, "_qt_audio_watchdog_tick", lambda: False)

    try:
        player.start_autoplay_worker()
        player.start_session_tracker_worker()
        player.start_qt_shell_supervisor_worker()
        player.start_qt_audio_watchdog_worker()

        threads = [
            player._AUTOPLAY_THREAD,
            player._SESSION_TRACKER_THREAD,
            player._QT_SHELL_SUPERVISOR_THREAD,
            player._QT_AUDIO_WATCHDOG_THREAD,
        ]
        assert all(t is not None and t.is_alive() for t in threads)

        t0 = time.monotonic()
        player.stop_background_workers(timeout=2.0)
        elapsed = time.monotonic() - t0

        assert elapsed < 0.75, f"workers did not wake early on stop event (took {elapsed:.2f}s)"
        assert all(not t.is_alive() for t in threads if t is not None)
        assert player._AUTOPLAY_THREAD_STARTED is False
        assert player._SESSION_TRACKER_THREAD_STARTED is False
        assert player._QT_SHELL_SUPERVISOR_THREAD_STARTED is False
        assert player._QT_AUDIO_WATCHDOG_THREAD_STARTED is False
    finally:
        player.stop_background_workers(timeout=1.0)


def test_background_worker_stop_event_is_generation_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restarting a worker while an older generation is finishing must not keep the old one alive."""
    player.stop_background_workers(timeout=1.0)
    monkeypatch.setenv("RELAYTV_QT_AUDIO_WATCHDOG_INTERVAL", "0.25")

    gen1_entered = threading.Event()
    gen1_release = threading.Event()
    gen1_ticks = 0
    gen2_ticks = 0
    gen1_thread_ref: list[threading.Thread] = []

    def tick() -> bool:
        nonlocal gen1_ticks, gen2_ticks
        if gen1_thread_ref and threading.current_thread() is gen1_thread_ref[0]:
            gen1_ticks += 1
            gen1_entered.set()
            gen1_release.wait(timeout=3.0)
        else:
            gen2_ticks += 1
        return False

    monkeypatch.setattr(player, "_qt_audio_watchdog_tick", tick)

    try:
        player.start_qt_audio_watchdog_worker()
        gen1 = player._QT_AUDIO_WATCHDOG_THREAD
        assert gen1 is not None
        gen1_thread_ref.append(gen1)
        assert gen1_entered.wait(timeout=2.0), "gen1 worker never ran its tick"

        # Stop while gen1 is still inside its tick, then immediately start gen2.
        player.stop_background_workers(timeout=0.05)
        player.start_qt_audio_watchdog_worker()
        gen2 = player._QT_AUDIO_WATCHDOG_THREAD
        assert gen2 is not None and gen2 is not gen1

        # Let gen1 finish its in-flight tick; it must exit because its own
        # generation stop_event remains set.
        gen1_release.set()
        gen1.join(timeout=1.5)
        assert not gen1.is_alive(), "gen1 worker stayed alive after restart"
        assert gen1_ticks == 1
        assert gen2.is_alive()
    finally:
        gen1_release.set()
        player.stop_background_workers(timeout=1.0)


# ---------------------------------------------------------------------------
# 5. iptv_service.parse_m3u hostname SSRF DNS memoization
# ---------------------------------------------------------------------------


def test_parse_m3u_memoizes_ssrf_dns_lookups_per_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated stream and logo hostnames must resolve via DNS at most once per parse_m3u call."""
    lookup_calls: list[str] = []

    def fake_has_forbidden_resolved(hostname: object) -> bool:
        norm = str(hostname or "").strip().lower().rstrip(".")
        lookup_calls.append(norm)
        return norm == "blocked.example"

    monkeypatch.setattr(
        iptv_service.url_boundary,
        "has_forbidden_resolved_address",
        fake_has_forbidden_resolved,
    )

    lines = ["#EXTM3U"]
    for i in range(20):
        # Alternate casing and trailing dot to verify normalized cache key.
        stream_host = "CDN.Example" if i % 2 == 0 else "cdn.example."
        logo_host = "Logos.Example" if i % 3 == 0 else "logos.example"
        lines.append(
            f'#EXTINF:-1 tvg-id="ch{i}" tvg-logo="https://{logo_host}/icon{i}.png",Channel {i}'
        )
        lines.append(f"https://{stream_host}/live/{i}.m3u8")
    for i in range(5):
        lines.append(
            f'#EXTINF:-1 tvg-id="bad{i}" tvg-logo="https://blocked.example/logo.png",Bad {i}'
        )
        lines.append(f"https://blocked.example/live/{i}.m3u8")
    # Allowed stream with blocked logo should keep channel but strip logo.
    lines.append(
        '#EXTINF:-1 tvg-id="mixed" tvg-logo="https://BLOCKED.Example/logo.png",Mixed'
    )
    lines.append("https://cdn.example/live/mixed.m3u8")

    playlist = "\n".join(lines) + "\n"
    entries = iptv_service.parse_m3u(playlist)

    assert len(entries) == 21
    assert entries[-1]["name"] == "Mixed"
    assert entries[-1]["logo_url"] == ""
    assert entries[0]["logo_url"] == "https://Logos.Example/icon0.png"
    assert sorted(lookup_calls) == ["blocked.example", "cdn.example", "logos.example"], (
        f"expected 1 DNS lookup per distinct host, got {len(lookup_calls)}: {lookup_calls}"
    )

    # A fresh parse_m3u call must re-evaluate DNS rather than caching across calls.
    lookup_calls.clear()
    iptv_service.parse_m3u(playlist)
    assert sorted(lookup_calls) == ["blocked.example", "cdn.example", "logos.example"]


# ---------------------------------------------------------------------------
# 6. CORE-2: reconcile_status_session skips no-op writes & persists outside MPV_LOCK
# ---------------------------------------------------------------------------


def test_reconcile_status_session_skips_unchanged_writes_and_persists_outside_mpv_lock(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Steady-state status polling must not rewrite session.json or hold MPV_LOCK on disk I/O."""
    from relaytv_app import playback_service

    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "NOW_PLAYING", {"title": "Clip"}, raising=False)
    monkeypatch.setattr(player, "playback_any_intent_loading", lambda: False)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "startup_session_restore_pending", lambda: False)
    monkeypatch.setattr(player, "_qt_runtime_active", lambda **_: False)
    monkeypatch.setattr(player, "is_playing", lambda: False)

    write_events: list[tuple[str, bool]] = []
    real_write = state._atomic_write_json

    def _spy_write(path, obj, **kwargs):
        lock_free = player.MPV_LOCK.acquire(blocking=False)
        if lock_free:
            player.MPV_LOCK.release()
        write_events.append((path, lock_free))
        return real_write(path, obj, **kwargs)

    monkeypatch.setattr(state, "_atomic_write_json", _spy_write)

    # Unchanged session state -> zero writes.
    sess, now_playing, playing, paused = playback_service.reconcile_status_session(
        sess="playing",
        playing=True,
        paused=False,
    )
    assert (sess, playing, paused) == ("playing", True, False)
    assert now_playing == {"title": "Clip"}
    assert write_events == []

    # Actual transition playing -> idle persists once, and MPV_LOCK is free during disk I/O.
    sess2, _now2, playing2, paused2 = playback_service.reconcile_status_session(
        sess="playing",
        playing=False,
        paused=False,
    )
    assert (sess2, playing2, paused2) == ("idle", False, False)
    assert state.SESSION_STATE == "idle"
    assert len(write_events) == 1
    assert write_events[0][1] is True, "MPV_LOCK was held while persisting session.json"
