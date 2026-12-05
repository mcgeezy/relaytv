# SPDX-License-Identifier: GPL-3.0-only
"""Revert-proof tests for player <-> resolver cancellation and prefetch coalescing."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

from relaytv_app import player, resolver, state


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            parts = stat_path.read_text(encoding="utf-8").split()
            if len(parts) >= 3 and parts[2] == "Z":
                return False
        except OSError:
            pass
    return True


def test_superseded_play_item_kills_inflight_resolver_subprocess_and_skips_telemetry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Superseding play_item during resolve_streams must terminate Popen promptly."""
    pid_file = tmp_path / "child.pid"
    started = threading.Event()
    orig_popen = resolver._ORIG_SUBPROCESS_POPEN

    def _spawn_sleeper(argv, **kwargs):
        first = os.path.basename(str(argv[0])) if argv else ""
        if first != "yt-dlp":
            return orig_popen(argv, **kwargs)
        cmd = [
            sys.executable,
            "-c",
            (
                "import os, pathlib, time\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
                "time.sleep(30)\n"
            ),
        ]
        proc = orig_popen(cmd, **kwargs)
        started.set()
        return proc

    monkeypatch.setattr(resolver.subprocess, "Popen", _spawn_sleeper)
    monkeypatch.setattr(resolver, "_ORIG_SUBPROCESS_POPEN", _spawn_sleeper)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "update_history_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *_a, **_k: None)

    baseline_state = resolver.get_resolver_runtime_state()
    outcome: dict[str, object] = {}

    def _run_play() -> None:
        try:
            player.play_item(
                {
                    "id": "cancel-1",
                    "title": "Slow Resolve",
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "provider": "youtube",
                },
                use_resolver=True,
                cec=False,
                clear_queue=False,
                mode="play_now",
                raise_on_superseded=True,
            )
            outcome["returned"] = True
        except BaseException as exc:
            outcome["exc"] = exc

    worker = threading.Thread(target=_run_play, daemon=True)
    worker.start()
    assert started.wait(timeout=3.0), "resolver subprocess did not start"
    deadline = time.monotonic() + 2.0
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert pid_file.exists(), "child process did not write pid marker"
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())

    t_retire = time.monotonic()
    player.retire_playback_intents("test_stop")
    worker.join(timeout=2.0)
    elapsed = time.monotonic() - t_retire

    assert not worker.is_alive(), "play_item remained blocked after supersession"
    assert elapsed < 1.0, f"cancellation took too long: {elapsed:.2f}s"
    assert isinstance(outcome.get("exc"), player._PlaybackSuperseded)
    assert not _pid_alive(child_pid), "superseded resolver child process survived"
    assert resolver.get_resolver_runtime_state() == baseline_state


def test_queue_prefetch_cancels_when_queue_cleared_while_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clearing the queue when idle must cancel an in-flight stream prefetch without cooldown."""
    entered = threading.Event()

    def _slow_ytdlp(url: str):
        entered.set()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            resolver._check_cancelled()
            time.sleep(0.02)
        return resolver.ResolvedStreams("https://cdn.example/video.mp4", None)

    monkeypatch.setattr(resolver, "resolve_streams_ytdlp", _slow_ytdlp)
    monkeypatch.setattr(resolver, "_invidious_enabled", lambda *_a, **_k: False)

    url = "https://www.youtube.com/watch?v=aBcDeFgHiJk"
    item = {"id": "q-1", "title": "Queued Video", "url": url, "provider": "youtube"}
    with state.QUEUE_LOCK:
        state.QUEUE[:] = [item]

    worker = threading.Thread(
        target=player._prefetch_queue_item_worker,
        args=(item, url),
        daemon=True,
    )
    worker.start()
    assert entered.wait(timeout=2.0), "prefetch did not enter resolver"

    # Clear the queue while no playback intent is active -> prefetch cancels immediately.
    with state.QUEUE_LOCK:
        state.QUEUE.clear()

    worker.join(timeout=1.5)
    assert not worker.is_alive(), "prefetch remained blocked after queue clear"
    assert "_prefetch_skip_until" not in item
    assert "_resolved_stream" not in item


def test_play_item_coalesces_with_inflight_queue_prefetch_when_item_popped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Popping the queued head into play_item must join the in-flight prefetch, not spawn twice."""
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def _coalesced_ytdlp(url: str):
        calls.append(url)
        entered.set()
        while not release.is_set():
            resolver._check_cancelled()
            time.sleep(0.02)
        return resolver.ResolvedStreams("https://cdn.example/coalesced.mp4", None)

    monkeypatch.setattr(resolver, "resolve_streams_ytdlp", _coalesced_ytdlp)
    monkeypatch.setattr(resolver, "_invidious_enabled", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "update_history_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_wait_for_resolved_media_availability", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **_k: None)
    monkeypatch.setattr(player, "note_playback_started", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *_a, **_k: True)
    monkeypatch.setattr(player, "start_mpv", lambda *_a, **_k: None)

    url = "https://www.youtube.com/watch?v=1234567890A"
    item = {"id": "q-coalesce", "title": "Coalesced Video", "url": url, "provider": "youtube"}
    with state.QUEUE_LOCK:
        state.QUEUE[:] = [item]

    prefetch_thread = threading.Thread(
        target=player._prefetch_queue_item_worker,
        args=(item, url),
        daemon=True,
    )
    prefetch_thread.start()
    assert entered.wait(timeout=2.0), "prefetch did not start"

    # Simulate Play Now popping the item from state.QUEUE right before play_item runs.
    with state.QUEUE_LOCK:
        popped = state.QUEUE.pop(0)

    play_result: dict[str, object] = {}

    def _run_play() -> None:
        play_result["now"] = player.play_item(
            popped,
            use_resolver=True,
            cec=False,
            clear_queue=False,
            mode="play_now",
            raise_on_superseded=True,
        )

    play_thread = threading.Thread(target=_run_play, daemon=True)
    play_thread.start()
    # Deterministically wait until play_thread has attached as subscriber #2 on _RESOLVE_INFLIGHT.
    join_deadline = time.monotonic() + 2.0
    joined_coalesced = False
    while time.monotonic() < join_deadline:
        with resolver._RESOLVE_INFLIGHT_LOCK:
            if any(len(entry.subscribers) >= 2 for entry in resolver._RESOLVE_INFLIGHT.values()):
                joined_coalesced = True
                break
        time.sleep(0.01)
    assert joined_coalesced, "play_item did not join the in-flight prefetch resolve"
    release.set()

    prefetch_thread.join(timeout=2.0)
    play_thread.join(timeout=2.0)
    assert not prefetch_thread.is_alive()
    assert not play_thread.is_alive()
    assert len(calls) == 1, f"expected single coalesced yt-dlp call, got {len(calls)}"
    now = play_result.get("now")
    assert isinstance(now, dict)
    assert now.get("stream") == "https://cdn.example/coalesced.mp4"


def test_app_lifespan_shutdown_stops_ytdlp_update_worker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """FastAPI lifespan teardown must stop the yt-dlp update worker cleanly."""
    from fastapi.testclient import TestClient

    from relaytv_app import main, upload_store, ytdlp_update

    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(main, "load_state_from_disk", lambda: None)
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(tmp_path / "uploads"))

    stop_calls: list[int] = []
    orig_stop = ytdlp_update.stop_worker

    def _spy_stop(*args, **kwargs):
        stop_calls.append(1)
        return orig_stop(*args, **kwargs)

    monkeypatch.setattr(ytdlp_update, "stop_worker", _spy_stop)
    app = main.create_app(testing=True)
    with TestClient(app):
        assert stop_calls == []
    assert len(stop_calls) == 1
