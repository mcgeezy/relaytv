# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
import sys

import pytest

from relaytv_app.config import runtime_config

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)


@pytest.fixture(scope="module")
def _module_route_app():
    from relaytv_app.main import create_app

    return create_app(testing=True)


@pytest.fixture
def route_app(_module_route_app, monkeypatch):
    """Reuse route registration only. These tests never enter the app lifespan."""
    from starlette.datastructures import State

    monkeypatch.setattr(_module_route_app, "state", State({"testing": True}))
    monkeypatch.setattr(_module_route_app, "dependency_overrides", {})
    return _module_route_app


@pytest.fixture(autouse=True)
def _runtime_config_env_lockstep():
    """Keep the global RuntimeConfig snapshot in lockstep with the test env.

    Production guarantees env/snapshot lockstep because every settings-bus
    write goes through RuntimeConfig.set_value. Tests mutate os.environ directly
    (monkeypatch), so re-sync the snapshot from env at test start (discarding
    leftovers from earlier tests) and after teardown (once monkeypatch has
    restored the environment). Tests that change a settings-bus variable
    mid-test and exercise a snapshot-reading consumer must call
    runtime_config.refresh_from_env() themselves after the change.
    """
    runtime_config.refresh_from_env()
    yield
    runtime_config.refresh_from_env()
    from relaytv_app import player

    player._ACTIVE_LANG_OVERRIDES.clear()
    player._PENDING_LOAD_PROVIDER = None
    player._LAST_MPV_SUB_FORCED_OFF = False
    player._LAST_MPV_SUB_HIDDEN = False
    player._LAST_SYNCED_YTDL_FORMAT = None
    player._ACTIVE_RUNTIME_OWNER = None
    player._YTDL_FORMAT_GENERATION = 0
    player._SESSION_RESTORE_ATTEMPTED = False
    player._SESSION_RESTORE_JF_AUTH_WAIT_STARTED = None
    from relaytv_app.integrations import jellyfin_service, plex_service

    jellyfin_service._RECENTLY_DELETED_ENCODINGS.clear()
    with plex_service._TIMELINE_LOCK:
        plex_service._TIMELINE_PENDING_EVENTS.clear()
        plex_service._TIMELINE_RETIRED_BEFORE_SEQ = 0


_YTDLP_PROVIDER_KEYS = (
    "YTDLP_FORMAT_YOUTUBE",
    "YTDLP_FORMAT_TWITCH",
    "YTDLP_FORMAT_TIKTOK",
    "YTDLP_FORMAT_RUMBLE",
    "YTDLP_FORMAT_BITCHUTE",
)


@pytest.fixture
def disable_arm_safe_ytdl(monkeypatch):
    monkeypatch.setenv("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", "0")


@pytest.fixture
def ytdlp_format_best(monkeypatch):
    monkeypatch.setenv("YTDLP_FORMAT", "best")
    for key in _YTDLP_PROVIDER_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def ytdlp_format_unset(monkeypatch):
    monkeypatch.delenv("YTDLP_FORMAT", raising=False)
    for key in _YTDLP_PROVIDER_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def stalled_qt_playback(monkeypatch):
    """Drive the supervisor with a fresh, stationary native VOD sample."""
    from relaytv_app import player, state

    now = {
        "history_id": "supervisor-stall",
        "url": "https://example.test/movie.mp4",
        "stream": "https://example.test/movie.mp4",
        "started": 1,
        "resume_pos": 120.0,
        "duration_sec": 7200.0,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", now)
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "_persist_session_payload", lambda *a: True)
    monkeypatch.setattr(player, "_QT_SHELL_PLAYBACK_PROGRESS_STATE", {})
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_STATE", {})
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0)
    for name in (
        "_qt_shell_supervisor_enabled",
        "_qt_shell_backend_enabled",
        "_qt_shell_running",
        "_is_playing",
    ):
        monkeypatch.setattr(player, name, lambda: True)
    monkeypatch.setattr(player, "_qt_shell_display_stable", lambda *a: True)
    for name in (
        "_qt_runtime_uses_external_mpv",
        "playback_transitioning",
        "auto_next_transitioning",
    ):
        monkeypatch.setattr(player, name, lambda: False)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **kw: None)
    monkeypatch.setattr(player, "qt_shell_runtime_telemetry", lambda **kw: {"freshness": "fresh"})
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_output_state",
        lambda **kw: {
            "path": now["stream"],
            "current_vo": "libmpv",
            "current_ao": "alsa",
            "paused": False,
            "playback_active": True,
            "core_idle": False,
            "eof_reached": False,
            "time_pos": 120.0,
            "duration": 7200.0,
        },
    )
    monkeypatch.setattr(
        player,
        "mpv_get",
        lambda prop: {
            "time-pos": 120.0,
            "pause": False,
            "duration": 7200.0,
        }.get(prop),
    )
    return now


@pytest.fixture(autouse=True)
def _clear_pending_overlay_toasts():
    """Toasts accepted with no subscriber are held process-wide; isolate tests."""
    from relaytv_app.routes.realtime import clear_pending_overlay_events

    clear_pending_overlay_events()
    yield
    clear_pending_overlay_events()
