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


# ---------------------------------------------------------------------------
# 7. CORE-4: Qt shell locking, ensure_qt_shell_idle MPV_LOCK coordination & MPV_PROC reap
# ---------------------------------------------------------------------------


def test_start_qt_shell_holds_qt_shell_lock_across_stop_and_spawn_and_reaps_mpv_proc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent _start_qt_shell calls must serialize stop+spawn and reap killed MPV_PROC."""
    import subprocess as _subprocess

    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(player, "_effective_audio_device", lambda _settings=None: "auto")
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *_a, **_k: "best")
    monkeypatch.setattr(player, "refresh_display_credentials", lambda env: dict(env))

    class _FakeProc:
        def __init__(self, pid: int, *, exited: bool = False) -> None:
            self.pid = pid
            self.terminated = False
            self.killed = False
            self.waited = False
            self._returncode: int | None = 0 if exited else None

        def poll(self) -> int | None:
            return self._returncode

        def terminate(self) -> None:
            self.terminated = True
            self._returncode = 0

        def kill(self) -> None:
            self.killed = True
            self._returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            self.waited = True
            if self._returncode is None:
                self._returncode = 0
            return self._returncode

    # Avoid real /proc scan touching host processes by restricting os.listdir("/proc").
    real_listdir = player.os.listdir
    monkeypatch.setattr(
        player.os,
        "listdir",
        lambda path: [] if path == "/proc" else real_listdir(path),
    )

    dead_mpv = _FakeProc(91001, exited=True)
    monkeypatch.setattr(player, "MPV_PROC", dead_mpv, raising=False)
    monkeypatch.setattr(player, "QT_SHELL_PROC", None, raising=False)

    first_spawn_entered = threading.Event()
    release_first_spawn = threading.Event()
    second_started = threading.Event()
    spawned: list[_FakeProc] = []
    spawn_lock = threading.Lock()

    def controlled_popen(args, **_kwargs):
        del args
        with spawn_lock:
            idx = len(spawned) + 1
            proc = _FakeProc(92000 + idx)
            spawned.append(proc)
        if idx == 1:
            first_spawn_entered.set()
            assert release_first_spawn.wait(timeout=3.0)
        return proc

    monkeypatch.setattr(player.subprocess, "Popen", controlled_popen)

    errors: list[BaseException] = []

    def run_start(url: str) -> None:
        try:
            player._start_qt_shell(url)
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run_start, args=("https://example.com/1.mp4",), daemon=True)
    t2 = threading.Thread(target=lambda: (second_started.set(), run_start("https://example.com/2.mp4")), daemon=True)
    try:
        t1.start()
        assert first_spawn_entered.wait(timeout=2.0), "first _start_qt_shell never reached Popen"

        # Exited MPV_PROC was reaped and cleared during _stop_qt_shell().
        assert dead_mpv.waited is True
        assert player.MPV_PROC is None

        # Second caller must block on QT_SHELL_LOCK rather than racing past _stop_qt_shell
        # while the first spawn has not yet assigned QT_SHELL_PROC.
        t2.start()
        assert second_started.wait(timeout=2.0)
        assert len(spawned) == 1
        release_first_spawn.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert not errors
        assert len(spawned) == 2
        assert spawned[0].terminated is True, "first Qt shell escaped teardown due to lock gap"
        assert player.QT_SHELL_PROC is spawned[1]
        assert isinstance(player.QT_SHELL_LOCK, type(threading.RLock()))
    finally:
        release_first_spawn.set()
        if t1.ident is not None:
            t1.join(timeout=2.0)
        if t2.ident is not None:
            t2.join(timeout=2.0)
        monkeypatch.setattr(player, "QT_SHELL_PROC", None, raising=False)
    del _subprocess


def test_ensure_qt_shell_idle_skips_when_mpv_lock_held_and_allows_same_thread_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ensure_qt_shell_idle must not race an in-flight start_mpv holding MPV_LOCK."""
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda **_: True)
    monkeypatch.setattr(player, "_has_x11_display", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_display_stable", lambda: True)

    starts: list[tuple[object, object]] = []
    monkeypatch.setattr(
        player,
        "_start_qt_shell",
        lambda stream_url=None, audio_url=None, **_kw: starts.append((stream_url, audio_url))
        or False,
    )

    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_mpv_lock() -> None:
        with player.MPV_LOCK:
            lock_held.set()
            release_lock.wait(timeout=3.0)

    holder = threading.Thread(target=hold_mpv_lock, daemon=True)
    try:
        holder.start()
        assert lock_held.wait(timeout=2.0)

        # Competing thread calling ensure_qt_shell_idle(force=True) must skip immediately
        # without blocking or killing/spawning a shell while MPV_LOCK is held by another thread.
        worker = threading.Thread(
            target=lambda: player.ensure_qt_shell_idle(force=True),
            daemon=True,
        )
        worker.start()
        worker.join(timeout=1.0)
        assert not worker.is_alive()
        assert starts == [], "ensure_qt_shell_idle spawned while another thread held MPV_LOCK"
    finally:
        release_lock.set()
        holder.join(timeout=2.0)

    # Same-thread owner (e.g. stop_mpv(restart_splash=True) under MPV_LOCK) still succeeds.
    with player.MPV_LOCK:
        player.ensure_qt_shell_idle(force=True)
    assert starts == [(None, None)]


# ---------------------------------------------------------------------------
# 8. CORE-6: Playback generation-fencing & resource-cleanup gaps
# ---------------------------------------------------------------------------


def test_resume_session_direct_stream_fences_publish_and_unpause_on_superseding_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct-stream resume_session must not publish or unpause after retirement."""
    closed_now = {
        "url": "https://example.com/clip.mp4",
        "stream": "https://cdn.example.com/clip.mp4",
        "title": "Closed Clip",
        "provider": "direct",
        "resume_pos": 33.0,
        "closed": True,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(closed_now), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(state, "SESSION_POSITION", 33.0, raising=False)
    monkeypatch.setattr(state, "persist_session", lambda: True)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *_a, **_k: None)

    in_load = threading.Event()
    release_load = threading.Event()
    unpause_calls: list[tuple[str, object]] = []

    def slow_load(stream_url, **_kwargs) -> bool:
        del stream_url
        in_load.set()
        assert release_load.wait(timeout=3.0)
        return True

    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", slow_load)
    monkeypatch.setattr(
        player,
        "mpv_set_result",
        lambda prop, val: unpause_calls.append((prop, val)) or {"error": "success"},
    )

    outcomes: list[tuple[dict, object]] = []
    errors: list[BaseException] = []

    def run_resume() -> None:
        try:
            outcomes.append(playback_service.resume_session())
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=run_resume, daemon=True)
    try:
        t.start()
        assert in_load.wait(timeout=2.0)
        # Concurrent Stop retires the resume intent while load holds MPV_LOCK.
        player.retire_playback_intents("concurrent_stop")
        state.update_session(
            now_playing=dict(closed_now),
            session_state="closed",
            persist=False,
        )
        release_load.set()
        t.join(timeout=2.0)
    finally:
        release_load.set()
        t.join(timeout=2.0)

    assert not errors
    assert unpause_calls == [], "superseded resume_session unpaused player"
    assert state.SESSION_STATE == "closed", "superseded resume_session overwrote SESSION_STATE"
    assert state.NOW_PLAYING["closed"] is True


def test_clear_session_waits_for_inflight_start_mpv_and_stops_uncommitted_playback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """clear_session must synchronize with MPV_LOCK and stop uncommitted in-flight media."""
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(state, "persist_session", lambda: True)
    monkeypatch.setattr(state, "persist_queue", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **_k: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *_a, **_k: None)

    runtime_active = {"playing": False}
    in_start_mpv = threading.Event()
    release_start_mpv = threading.Event()
    clear_done = threading.Event()
    stop_calls: list[str] = []

    def blocking_start_mpv(stream_url, **_kwargs) -> None:
        del stream_url
        in_start_mpv.set()
        assert release_start_mpv.wait(timeout=3.0)
        runtime_active["playing"] = True

    def fake_stop_mpv(**_kwargs) -> None:
        runtime_active["playing"] = False
        stop_calls.append("stopped")

    monkeypatch.setattr(player, "start_mpv", blocking_start_mpv)
    monkeypatch.setattr(player, "stop_mpv", fake_stop_mpv)
    monkeypatch.setattr(player, "is_playing", lambda: runtime_active["playing"])

    play_errors: list[BaseException] = []
    clear_errors: list[BaseException] = []

    def run_play() -> None:
        try:
            player.play_item(
                {"url": "https://example.com/orphan.mp4", "title": "Orphan"},
                use_resolver=False,
                cec=False,
                clear_queue=False,
                mode="play_now",
            )
        except BaseException as exc:
            play_errors.append(exc)

    def run_clear() -> None:
        try:
            playback_service.clear_session()
        except BaseException as exc:
            clear_errors.append(exc)
        finally:
            clear_done.set()

    t_play = threading.Thread(target=run_play, daemon=True)
    t_clear = threading.Thread(target=run_clear, daemon=True)
    try:
        t_play.start()
        assert in_start_mpv.wait(timeout=2.0), "play_item never entered start_mpv"
        t_clear.start()
        # clear_session must wait on MPV_LOCK rather than finishing while start_mpv runs.
        assert not clear_done.wait(timeout=0.08), "clear_session bypassed in-flight MPV_LOCK load"
        release_start_mpv.set()
        t_play.join(timeout=2.0)
        t_clear.join(timeout=2.0)
    finally:
        release_start_mpv.set()
        t_play.join(timeout=2.0)
        t_clear.join(timeout=2.0)

    assert not play_errors and not clear_errors
    assert runtime_active["playing"] is False, "in-flight start_mpv left orphaned active playback"
    assert stop_calls == ["stopped"]
    assert player.has_uncommitted_playback_load() is False
    assert state.NOW_PLAYING is None
    assert state.SESSION_STATE == "idle"


@pytest.mark.parametrize("mode", ["classic", "qt_keep_shell", "qt_fallback_stop_mpv"])
def test_clear_session_resets_active_session_with_real_stop_wrappers(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """clear_session must reset and persist an active session through the real stop wrappers."""
    import json

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.terminated = False
            self.killed = False
            self.waited = False
            self._returncode: int | None = None

        def poll(self) -> int | None:
            return self._returncode

        def terminate(self) -> None:
            self.terminated = True
            self._returncode = 0

        def kill(self) -> None:
            self.killed = True
            self._returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            self.waited = True
            if self._returncode is None:
                self._returncode = 0
            return self._returncode

    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE_FILE", "session.json", raising=False)
    monkeypatch.setattr(state, "QUEUE_STATE_FILE", "queue.json", raising=False)
    state.reset_persistence_health_for_tests()

    ipc_file = tmp_path / "mpv.sock"
    monkeypatch.setattr(player, "IPC_PATH", str(ipc_file), raising=False)
    monkeypatch.delenv("MPV_IPC_PATH", raising=False)

    real_listdir = player.os.listdir
    monkeypatch.setattr(
        player.os,
        "listdir",
        lambda path: [] if path == "/proc" else real_listdir(path),
    )

    ipc_commands: list[list[object]] = []
    monkeypatch.setattr(player, "mpv_get", lambda _prop: None)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda _props: {
            "core-idle": False,
            "eof-reached": False,
            "path": "https://example.com/active.mp4",
        },
    )

    fake_mpv: _FakeProc | None = None
    fake_qt: _FakeProc | None = None

    if mode == "classic":
        monkeypatch.setenv("RELAYTV_PLAYER_BACKEND", "mpv")
        fake_mpv = _FakeProc(94001)
        monkeypatch.setattr(player, "MPV_PROC", fake_mpv, raising=False)
        monkeypatch.setattr(player, "QT_SHELL_PROC", None, raising=False)
    else:
        monkeypatch.setenv("RELAYTV_PLAYER_BACKEND", "qt")
        monkeypatch.setenv("RELAYTV_QT_RUNTIME_MODE", "embed")
        monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda **_: True)
        ipc_file.write_text("", encoding="utf-8")
        fake_qt = _FakeProc(94002)
        monkeypatch.setattr(player, "MPV_PROC", None, raising=False)
        monkeypatch.setattr(player, "QT_SHELL_PROC", fake_qt, raising=False)

        def fake_mpv_command(cmd: list[object]) -> dict[str, object]:
            ipc_commands.append(list(cmd))
            if mode == "qt_keep_shell":
                return {"error": "success"}
            return {"error": "ipc_unavailable"}

        monkeypatch.setattr(player, "mpv_command", fake_mpv_command)

    player.clear_uncommitted_playback_load()
    active_item = {
        "url": "https://example.com/active.mp4",
        "title": "Active Demo",
        "resume_pos": 42.0,
    }
    state.update_session(
        now_playing=dict(active_item),
        session_state="playing",
        session_position=42.0,
        pause_reason=None,
        persist=True,
    )
    assert player.is_playing() is True

    persist_calls = 0
    real_persist_session = state.persist_session

    def spy_persist_session() -> bool:
        nonlocal persist_calls
        persist_calls += 1
        return real_persist_session()

    monkeypatch.setattr(state, "persist_session", spy_persist_session)

    # Exercise real playback_service.clear_session(), stop_all/stop_keep_shell,
    # player.stop_mpv(), and player.stop_playback_keep_qt_shell() — only process/IPC is stubbed.
    playback_service.clear_session()

    if mode == "classic":
        assert fake_mpv is not None and fake_mpv.terminated is True
        assert player.MPV_PROC is None
    elif mode == "qt_keep_shell":
        assert ["stop"] in ipc_commands
        assert fake_qt is not None and fake_qt.terminated is False
        assert player.QT_SHELL_PROC is fake_qt
    else:
        assert ["stop"] in ipc_commands
        assert fake_qt is not None and fake_qt.terminated is True
        assert player.QT_SHELL_PROC is None

    assert player.has_uncommitted_playback_load() is False
    assert state.SESSION_STATE == "idle"
    assert state.NOW_PLAYING is None
    assert state.SESSION_POSITION is None
    assert persist_calls == 1

    persisted = json.loads((tmp_path / "session.json").read_text(encoding="utf-8"))
    assert persisted["session_state"] == "idle"
    assert persisted["now_playing"] is None
    assert persisted["session_position"] is None


def test_seek_plex_conversion_does_not_pause_superseding_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Superseded seek_plex_conversion must never pause the superseding playback."""
    plex_now = {
        "provider": "plex",
        "plex_item_id": "plex-1",
        "plex_stream_mode": "transcode",
        "duration_sec": 600.0,
        "url": "https://plex.invalid/item",
    }
    replacement_now = {
        "provider": "youtube",
        "url": "https://youtu.be/new",
        "title": "New Video",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(plex_now), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "paused", raising=False)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda _props: {"time-pos": 50.0, "duration": 600.0, "pause": True},
    )

    pause_calls: list[tuple[str, object]] = []
    mark_paused_calls: list[bool] = []
    monkeypatch.setattr(
        player,
        "mpv_set_result",
        lambda prop, val: pause_calls.append((prop, val)) or {"error": "success"},
    )
    monkeypatch.setattr(
        playback_service,
        "mark_paused",
        lambda paused, **_kw: mark_paused_calls.append(bool(paused)),
    )

    def superseded_play_now(_item, *, raise_on_superseded=False, **_kwargs):
        # Competing Play supersedes during Plex seek restart.
        player.claim_playback_intent()
        monkeypatch.setattr(state, "NOW_PLAYING", dict(replacement_now), raising=False)
        monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
        if raise_on_superseded:
            raise player.PlaybackSupersededError("post_resolve")
        return dict(replacement_now)

    monkeypatch.setattr(playback_service, "play_now", superseded_play_now)

    res = playback_service.seek_plex_conversion(target_sec=180.0)
    assert isinstance(res, dict)
    assert pause_calls == [], "superseded Plex seek paused the superseding item"
    assert mark_paused_calls == []
    assert res.get("superseded") is True
    assert state.SESSION_STATE == "playing"
    assert state.NOW_PLAYING == replacement_now


def test_play_item_run_owned_cleans_streams_and_captures_latest_outgoing_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run_owned supersession cleans Plex/relay streams; _outgoing_now is captured pre-replace."""
    from relaytv_app.integrations import plex_service

    monkeypatch.setattr(state, "persist_session", lambda: True)
    monkeypatch.setattr(state, "persist_queue", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **_k: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda *_a, **_k: None)

    stopped_plex: list[str] = []
    monkeypatch.setattr(
        plex_service,
        "stop_transcode_stream",
        lambda url: stopped_plex.append(str(url)),
    )
    monkeypatch.setattr(
        plex_service.catalog_service,
        "resolve_playback_item",
        lambda item, start_pos=None: {
            **dict(item),
            "url": "http://127.0.0.1:8787/plex/stream/transcode-leak-test",
            "plex_stream_mode": "transcode",
        },
    )

    # Supersede right after post_item_prepare / validate_user_url, immediately before
    # _run_owned("pre_queue_clear", ...).
    orig_validate = player.validate_user_url

    def supersede_before_queue_clear(url: str) -> str:
        validated = orig_validate(url)
        player.claim_playback_intent()
        return validated

    monkeypatch.setattr(player, "validate_user_url", supersede_before_queue_clear)
    monkeypatch.setattr(state, "QUEUE", [{"url": "https://example.com/q1.mp4"}], raising=False)

    with pytest.raises(player.PlaybackSupersededError):
        player.play_item(
            {
                "provider": "plex",
                "plex_item_id": "plex-item-1",
                "url": "https://plex.invalid/item",
                "title": "Plex Item",
            },
            use_resolver=False,
            cec=False,
            clear_queue=True,
            mode="play_now",
            raise_on_superseded=True,
        )
    assert stopped_plex == ["http://127.0.0.1:8787/plex/stream/transcode-leak-test"]
    assert len(state.QUEUE) == 1

    # Restore validate_user_url and verify _outgoing_now is captured right before replacement,
    # reflecting state changes during slow resolve_streams.
    monkeypatch.setattr(player, "validate_user_url", orig_validate)
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {
            "url": "https://youtube.com/watch?v=old",
            "history_id": "hist-old",
            "resume_pos": 5.0,
            "stream": "http://127.0.0.1:8787/postlive/tok_initial.mkv",
        },
        raising=False,
    )
    history_snapshots: list[dict] = []
    closed_relays: list[str] = []
    monkeypatch.setattr(
        player,
        "update_history_progress",
        lambda now, **_kw: history_snapshots.append(dict(now) if isinstance(now, dict) else {}),
    )
    monkeypatch.setattr(
        postlive_relay,
        "close_session",
        lambda tok, *, reason: closed_relays.append(f"{tok}:{reason}"),
    )
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *_a, **_k: True)

    def resolve_while_outgoing_advances(_url: str):
        # Simulate session tracker advancing NOW_PLAYING while resolution is in flight.
        monkeypatch.setattr(
            state,
            "NOW_PLAYING",
            {
                "url": "https://youtube.com/watch?v=old",
                "history_id": "hist-old",
                "resume_pos": 88.5,
                "stream": "http://127.0.0.1:8787/postlive/tok_latest.mkv",
            },
            raising=False,
        )
        return ("https://cdn.example.com/new.mp4", None)

    monkeypatch.setattr(player, "resolve_streams", resolve_while_outgoing_advances)

    player.play_item(
        {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "title": "New"},
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="play_now",
    )
    assert history_snapshots and history_snapshots[-1]["resume_pos"] == 88.5
    assert "tok_latest:playback replaced" in closed_relays


# ---------------------------------------------------------------------------
# 9. CORE-8: Skip redundant volume writes & persist session outside global locks
# ---------------------------------------------------------------------------


def test_persist_runtime_volume_skips_unchanged_and_session_persists_outside_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Volume writes skip unchanged values; session disk writes run outside MPV/INTENT/SESSION locks."""
    settings_updates: list[dict] = []
    monkeypatch.setattr(state, "get_settings", lambda: {"volume": 85.0})
    monkeypatch.setattr(
        state,
        "update_settings",
        lambda patch: settings_updates.append(dict(patch)) or {"volume": patch["volume"]},
    )
    monkeypatch.setattr(player, "mpv_get", lambda prop: 85.0 if prop == "volume" else None)

    player._persist_runtime_volume_before_stop()
    assert settings_updates == [], "unchanged volume triggered redundant settings write"

    monkeypatch.setattr(player, "mpv_get", lambda prop: 60.0 if prop == "volume" else None)
    player._persist_runtime_volume_before_stop()
    assert settings_updates == [{"volume": 60.0}]

    # Verify MPV_LOCK, _INTENT_LOCK, and SESSION_LOCK are all free during persist_session()
    # across _apply_enriched_metadata_to_active_playback, _restart_active_qt_shell_playback,
    # and complete_peer_handoff.
    lock_observations: list[tuple[bool, bool, bool]] = []

    def _probe_locks_from_other_thread() -> tuple[bool, bool, bool]:
        res: list[tuple[bool, bool, bool]] = []

        def probe() -> None:
            mpv_free = player.MPV_LOCK.acquire(blocking=False)
            if mpv_free:
                player.MPV_LOCK.release()
            intent_free = player._INTENT_LOCK.acquire(blocking=False)
            if intent_free:
                player._INTENT_LOCK.release()
            sess_free = state.SESSION_LOCK.acquire(blocking=False)
            if sess_free:
                state.SESSION_LOCK.release()
            res.append((mpv_free, intent_free, sess_free))

        t = threading.Thread(target=probe, daemon=True)
        t.start()
        t.join(timeout=1.0)
        return res[0]

    monkeypatch.setattr(
        state,
        "_persist_session_payload",
        lambda payload, version=None: lock_observations.append(_probe_locks_from_other_thread())
        or True,
    )

    # 1) _apply_enriched_metadata_to_active_playback
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {
            "url": "https://example.com/v.mp4",
            "title": "https://example.com/v.mp4",
            "_metadata_lightweight": True,
        },
        raising=False,
    )
    player._apply_enriched_metadata_to_active_playback(
        {"url": "https://example.com/v.mp4", "title": "Enriched Title"},
        "https://example.com/v.mp4",
    )
    assert lock_observations[-1] == (True, True, True)

    # 2) _restart_active_qt_shell_playback
    intent = player.claim_playback_intent()
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {
            "url": "https://example.com/v.mp4",
            "stream": "https://example.com/v.mp4",
            "title": "Enriched Title",
            "started": 100,
            "history_id": "h-core8",
        },
        raising=False,
    )
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player, "_current_runtime_position", lambda: 12.0)
    monkeypatch.setattr(player, "_current_runtime_paused", lambda: False)
    monkeypatch.setattr(player, "start_mpv", lambda *_a, **_k: None)
    assert player._restart_active_qt_shell_playback("test_recover", playback_intent=intent) is True
    assert lock_observations[-1] == (True, True, True)

    # 3) complete_peer_handoff
    intent2 = player.claim_playback_intent()
    monkeypatch.setattr(player, "stop_mpv", lambda **_k: None)
    assert (
        playback_service.complete_peer_handoff(
            {"playback_intent": intent2, "item": {"url": "https://example.com/v.mp4"}},
            idle_surface_enabled=False,
        )
        is True
    )
    assert lock_observations[-1] == (True, True, True)


# ---------------------------------------------------------------------------
# 10. CORE-10: Lifespan shutdown order, timer cancellation & CEC start/stop races
# ---------------------------------------------------------------------------


def test_lifespan_shutdown_stops_workers_and_cancels_timer_before_unconditional_stop_mpv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lifespan teardown must cancel natural-idle timer & stop_mpv even when workers_enabled=False."""
    from fastapi.testclient import TestClient
    from relaytv_app import main as app_main

    monkeypatch.setattr(app_main, "load_state_from_disk", lambda: None)
    monkeypatch.setattr(app_main.upload_store, "cleanup_uploads", lambda _s: None)
    monkeypatch.setattr(app_main.postlive_relay, "sweep_spool_root", lambda: 0)

    events: list[str] = []
    real_stop_workers = player.stop_background_workers

    def tracked_stop_workers(*args, **kwargs) -> None:
        events.append("stop_background_workers")
        real_stop_workers(*args, **kwargs)

    monkeypatch.setattr(player, "stop_background_workers", tracked_stop_workers)
    monkeypatch.setattr(
        app_main,
        "stop_mpv",
        lambda *, restart_splash=True: events.append(f"stop_mpv:{restart_splash}"),
    )
    monkeypatch.setattr(
        app_main, "stop_x11_overlay", lambda: events.append("stop_x11_overlay")
    )
    monkeypatch.setattr(
        app_main, "stop_splash_screen", lambda: events.append("stop_splash_screen")
    )
    monkeypatch.setattr(
        app_main, "stop_cec_monitor", lambda: events.append("stop_cec_monitor")
    )

    ensure_idle_calls: list[str] = []
    monkeypatch.setattr(
        player, "ensure_qt_shell_idle", lambda **_kw: ensure_idle_calls.append("called")
    )
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda **_: True)
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "closed", raising=False)

    # Arm _NATURAL_IDLE_ENSURE_TIMER during testing=True (workers_enabled=False) lifespan.
    with TestClient(app_main.create_app(testing=True)):
        player._handle_playback_idle_no_queue()
        assert player._NATURAL_IDLE_ENSURE_TIMER is not None
        armed_timer = player._NATURAL_IDLE_ENSURE_TIMER

    assert player._NATURAL_IDLE_ENSURE_TIMER is None
    # Even if a timer callback had already woken up right as shutdown ran, it must no-op.
    armed_timer.function(*armed_timer.args, **armed_timer.kwargs)
    assert ensure_idle_calls == []

    assert "stop_background_workers" in events
    assert "stop_mpv:False" in events
    assert "stop_cec_monitor" in events
    assert events.index("stop_background_workers") < events.index("stop_mpv:False")
    assert events.index("stop_mpv:False") < events.index("stop_x11_overlay")
    assert events.index("stop_mpv:False") < events.index("stop_splash_screen")


def test_cec_monitor_start_serializes_under_lock_and_stop_escalates_to_kill() -> None:
    """start_cec_monitor prevents duplicate monitor threads; stop_cec_monitor escalates to kill()."""
    import subprocess as _subprocess
    from relaytv_app import cec_controller

    proc_box: list[object] = [None]
    thread_box: list[threading.Thread | None] = [None]
    stop_ev = threading.Event()
    ctrl_lock = threading.RLock()

    avail_entered = threading.Barrier(2)
    loop_release = threading.Event()
    loop_starts = 0
    loop_starts_lock = threading.Lock()

    def loop_fn() -> None:
        nonlocal loop_starts
        with loop_starts_lock:
            loop_starts += 1
        loop_release.wait(timeout=3.0)

    bindings = cec_controller.CecRuntimeBindings(
        controller_lock=ctrl_lock,
        write_lock=threading.Lock(),
        monitor_stop=stop_ev,
        controller_status=cec_controller.default_controller_status(),
        availability_status=cec_controller.default_availability_status(),
        get_proc=lambda: proc_box[0],
        set_proc=lambda p: proc_box.__setitem__(0, p),
        get_monitor_thread=lambda: thread_box[0],
        set_monitor_thread=lambda t: thread_box.__setitem__(0, t),
        get_last_standby=lambda: 0.0,
        set_last_standby=lambda _ts: None,
        get_settings=lambda: {"cec_enabled": "1"},
        get_tv_addr=lambda: "0",
        get_monitor_log_level=lambda: "13",
        run_subprocess=lambda *a, **kw: None,  # type: ignore[return-value]
        popen_subprocess=lambda *a, **kw: None,  # type: ignore[return-value]
        probe_status=lambda force=False: {"available": True},
        start_monitor=lambda: None,
        send_cmds=lambda _c: None,
        is_playing=lambda: False,
        mpv_lock=threading.Lock(),
        mpv_get=lambda _n: None,
        mpv_set=lambda _n, _v: True,
        get_pause_reason=lambda: None,
        on_tv_state=lambda **_kw: None,
        on_standby_paused=lambda _p, _c: None,
        on_input_away_paused=lambda _p: None,
        on_input_return_resumed=lambda: None,
        on_timeline_notify=lambda _n, _s, _p: None,
        on_standby_event=lambda: None,
        on_source_switch_event=lambda _ph, _ev: None,
    )

    def synchronized_avail() -> bool:
        avail_entered.wait(timeout=2.0)
        return True

    t1 = threading.Thread(
        target=lambda: cec_controller.start_cec_monitor(
            bindings, loop_target=loop_fn, available_fn=synchronized_avail
        ),
        daemon=True,
    )
    t2 = threading.Thread(
        target=lambda: cec_controller.start_cec_monitor(
            bindings, loop_target=loop_fn, available_fn=synchronized_avail
        ),
        daemon=True,
    )
    try:
        t1.start()
        t2.start()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert loop_starts == 1, f"expected 1 cec-monitor thread, got {loop_starts}"

        class _WedgedCecProc:
            def __init__(self) -> None:
                self.terminated = False
                self.killed = False
                self.wait_calls = 0

            def poll(self) -> int | None:
                return -9 if self.killed else None

            def terminate(self) -> None:
                self.terminated = True

            def kill(self) -> None:
                self.killed = True
                loop_release.set()

            def wait(self, timeout: float | None = None) -> int:
                self.wait_calls += 1
                if not self.killed:
                    raise _subprocess.TimeoutExpired(cmd="cec-client", timeout=timeout or 1.5)
                return -9

        wedged = _WedgedCecProc()
        proc_box[0] = wedged
        cec_controller.stop_cec_monitor(bindings)
        assert wedged.terminated is True
        assert wedged.killed is True
        assert wedged.wait_calls >= 2
        assert proc_box[0] is None
    finally:
        loop_release.set()
        if thread_box[0] is not None:
            thread_box[0].join(timeout=2.0)
