# SPDX-License-Identifier: GPL-3.0-only
"""Polling costs and state transitions at the mpv and TV boundaries."""

from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import Mock

import pytest

from relaytv_app import cec_automation, playback_service, player, state


def test_idle_qt_needs_only_core_idle(monkeypatch, tmp_path):
    monkeypatch.setattr(player, "IPC_PATH", str(tmp_path))
    for name in ("_qt_shell_backend_enabled", "_qt_shell_running"):
        monkeypatch.setattr(player, name, lambda: True)
    for name in ("_qt_runtime_uses_external_mpv", "playback_transitioning"):
        monkeypatch.setattr(player, name, lambda: False)
    snap = {"mpv_runtime_core_idle": True, "mpv_runtime_sample_detail": "subprocess_runtime_ipc"}
    monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: (snap, 0, "ok"))
    monkeypatch.setattr(player, "_qt_runtime_active", lambda **kw: False)
    monkeypatch.setattr(player, "_mpv_poll_cache_ttl_sec", lambda: 0)
    ipc = Mock(return_value=[])
    monkeypatch.setattr(player, "_mpv_ipc_request_many", ipc)
    assert not player.is_playing()
    ipc.assert_not_called()
    probe = Mock(side_effect=[{"core-idle": None}, {"path": "film"}])
    monkeypatch.setattr(player, "mpv_get_many", probe)
    assert player.is_playing()
    assert [call.args[0] for call in probe.call_args_list] == [["core-idle"], ["path"]]


def test_idle_status_skips_native_probe(monkeypatch):
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    for name in (
        "is_playing",
        "playback_transitioning",
        "playback_any_intent_loading",
        "startup_session_restore_pending",
        "drm_qt_waiting_for_recovery",
    ):
        monkeypatch.setattr(player, name, lambda: False)
    probe = Mock(return_value=True)
    monkeypatch.setattr(player, "_qt_runtime_active", probe)
    assert playback_service.reconcile_status_session(sess="idle", playing=False, paused=False) == (
        "idle",
        None,
        False,
        False,
    )
    probe.assert_not_called()


def test_autoplay_skips_only_settled_empty_ticks_after_restore(monkeypatch):
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(state, "QUEUE", [])
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", False)
    intent = player.current_playback_intent()
    monkeypatch.setattr(player, "_capture_startup_restore_baseline_intent", lambda: intent)
    for reason in ("qt_runtime", "jellyfin_auth"):
        monkeypatch.setattr(player, f"_startup_session_restore_waiting_for_{reason}", lambda: False)
    restore = Mock(return_value=False)
    monkeypatch.setattr(player, "_restore_session_on_startup_if_needed", restore)
    probe = Mock(return_value=False)
    monkeypatch.setattr(player, "_playback_runtime_idle_or_ended", probe)
    ticks = iter([1, 2, 3, 4])

    def wait(*args):
        tick = next(ticks)
        if tick == 3:
            state.QUEUE.append({"url": "https://example.org/film"})
        return tick == 4

    monkeypatch.setattr(player, "_worker_wait", wait)
    player._autoplay_next_worker()
    restore.assert_called_once_with(expected_intent=intent)
    probe.assert_called_once()


@pytest.mark.parametrize("playing", [True, False])
def test_qt_eof_uses_one_publication(monkeypatch, playing):
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "file:///film"})
    for name in (
        "playback_transitioning",
        "auto_next_transitioning",
        "drm_qt_waiting_for_recovery",
    ):
        monkeypatch.setattr(player, name, lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: playing)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    sample = Mock(return_value={"mpv_runtime_eof_reached": True})
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", sample)
    monkeypatch.setattr(player, "_runtime_gap_completion_plausible", lambda *a, **kw: True)
    assert player._playback_runtime_idle_or_ended()
    sample.assert_called_once()


def test_rumble_prefetch_returns_while_classification_is_blocked(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    item = {"url": "https://rumble.com/v12345-test.html", "provider": "rumble"}
    monkeypatch.setattr(player, "_item_needs_metadata_prefetch", lambda item: False)
    monkeypatch.setenv("RELAYTV_QUEUE_PREFETCH_PROVIDERS", "rumble")
    resolve = Mock()
    monkeypatch.setattr(player, "resolve_streams", resolve)
    workers = []

    def classify(url):
        workers.append(threading.current_thread())
        entered.set()
        release.wait(5)
        return {"is_live": True}

    monkeypatch.setattr(player, "ytdlp_info", classify)
    with ThreadPoolExecutor(1) as pool:
        enqueue = pool.submit(player.prefetch_queue_item_stream, item)
        try:
            assert entered.wait(2)
            assert enqueue.result(timeout=1)
        finally:
            release.set()
    workers[0].join(2)
    assert item.get("is_live") and item["url"] not in player._QUEUE_PREFETCH_INFLIGHT
    resolve.assert_not_called()


def test_disabled_cec_only_reads_settings_on_revision(monkeypatch):
    settings = {"tv_idle_standby_min": 0, "tv_poll_interval_sec": 0}
    monkeypatch.setattr(state, "SETTINGS", settings)
    read = Mock(side_effect=state.get_settings)
    monkeypatch.setattr(state, "get_settings", read)
    enabled = Mock(return_value=False)
    monkeypatch.setattr(player, "cec_monitor_enabled", enabled)
    scheduler = cec_automation.TvAutomation()
    scheduler.tick()
    scheduler.tick()
    read.assert_called_once()
    enabled.assert_not_called()
    monkeypatch.setattr(state, "_SETTINGS_MUTATION_VERSION", state._SETTINGS_MUTATION_VERSION + 1)
    scheduler.tick()
    assert read.call_count == 2
    settings["tv_poll_interval_sec"] = 20
    scheduler.tick()
    enabled.assert_called_once()
