# SPDX-License-Identifier: GPL-3.0-only
"""Focused tests for non-reentrant Jellyfin status, attribution guards, and origin isolation."""

from __future__ import annotations

import io
import threading
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from relaytv_app import discovery_mdns, player, routes, state
from relaytv_app.config import runtime_config
from relaytv_app.integrations import browse_service, jellyfin_receiver, jellyfin_service, jellyfin_ws
from relaytv_app.main import create_app


ALICE_UID = "0123456789abcdef0123456789abcdef"
PRIMARY_URL = "http://127.0.0.1:8096"
OTHER_URL = "http://192.168.1.99:8096"


def _configure_receiver(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool = True,
    running: bool = True,
    server_url: str = PRIMARY_URL,
    auth_mode: str = "shared_api_key",
    api_key: str = "admin-shared-key",
    authenticated: bool = False,
) -> None:
    jellyfin_receiver.clear_user_active_cache()
    jellyfin_service.reset_command_state()
    for attr, val in (
        ("_API_KEY", api_key),
        ("_AUTH_MODE", auth_mode),
        ("_ACCESS_TOKEN", "user-tok" if authenticated else ""),
        ("_AUTH_USER_ID", ALICE_UID if authenticated else ""),
    ):
        monkeypatch.setattr(jellyfin_receiver, attr, val)
    for key, val in {
        "enabled": enabled, "running": running, "server_url": server_url,
        "device_id": "relaytv-living", "device_name": "Living Room",
        "auth_mode": auth_mode, "api_key_configured": bool(api_key),
        "authenticated": authenticated, "auth_user_id": ALICE_UID if authenticated else "",
        "heartbeat_sec": 5,
    }.items():
        monkeypatch.setitem(jellyfin_receiver._STATUS, key, val)
    runtime_config.set_value("RELAYTV_JELLYFIN_USER_ID", "")
    runtime_config.set_value("RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION", "initiating_user")


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    # A previous receiver test may still have a control socket checking status.
    jellyfin_ws.stop()
    for attr, val in (
        ("STATE_DIR", str(tmp_path)), ("QUEUE", state._RevisionedQueue()),
        ("HISTORY", []), ("NOW_PLAYING", None), ("SESSION_STATE", "idle"),
        ("SESSION_POSITION", None), ("SESSION_PAUSE_REASON", None),
    ):
        monkeypatch.setattr(state, attr, val, raising=False)
    state.load_settings()
    _configure_receiver(monkeypatch)
    return monkeypatch


@pytest.mark.parametrize(
    ("now_item", "expect_attributed", "expect_origin_checks"),
    [
        pytest.param(
            {"url": f"{PRIMARY_URL}/Videos/ep-1/stream?Static=true", "provider": "jellyfin", "jellyfin_item_id": "ep-1"},
            False,
            False,
            id="live_direct_no_user",
        ),
        pytest.param(
            {
                "url": f"{PRIMARY_URL}/Videos/ep-2/stream?Static=true",
                "provider": "jellyfin",
                "jellyfin_item_id": "ep-2",
                "jellyfin_controlling_user_id": "not-a-guid",
            },
            False,
            False,
            id="live_direct_invalid_user",
        ),
        pytest.param(
            {
                "url": f"{PRIMARY_URL}/Videos/ep-3/stream?Static=true&PlaySessionId=ps-1",
                "provider": "jellyfin",
                "jellyfin_item_id": "ep-3",
                "jellyfin_play_session_id": "ps-1",
                "jellyfin_controlling_user_id": ALICE_UID,
            },
            True,
            True,
            id="genuine_live_cast",
        ),
    ],
)
def test_real_get_status_bounded_and_nonreentrant(
    isolated_env, now_item: dict, expect_attributed: bool, expect_origin_checks: bool
) -> None:
    """Real GET /status & /integrations/jellyfin/status stay non-reentrant with bounded probes."""
    monkeypatch = isolated_env
    state.NOW_PLAYING = dict(now_item)
    state.SESSION_STATE = "playing"

    playing_flag = [True]
    player_probes: list[int] = []
    monkeypatch.setattr(player, "is_playing", lambda: (player_probes.append(1) or bool(playing_flag[0])))
    monkeypatch.setattr(
        player, "mpv_get_many", lambda _k: {"pause": False, "volume": 80.0, "mute": False, "time-pos": 42.0, "duration": 600.0}
    )
    monkeypatch.setattr(
        routes, "_runtime_capabilities", lambda playing=False: {"player_backend": "mpv", "backend_ready": True, "ipc_socket_exists": True}
    )
    monkeypatch.setattr(discovery_mdns, "status", lambda: {"active": False, "service_type": ""})
    monkeypatch.setattr(browse_service, "load_servers_store", lambda: {"version": 1, "servers": []})

    counts = {"status": 0, "attr": 0, "belongs": 0}
    orig_status = jellyfin_receiver.status
    orig_attr = jellyfin_receiver._ATTRIBUTION_STATUS_PROVIDER
    orig_belongs = jellyfin_service._belongs_to_primary_jellyfin
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: counts.__setitem__("status", counts["status"] + 1) or orig_status())
    monkeypatch.setattr(jellyfin_receiver, "_ATTRIBUTION_STATUS_PROVIDER", lambda st=None: counts.__setitem__("attr", counts["attr"] + 1) or orig_attr(st))
    monkeypatch.setattr(jellyfin_service, "_belongs_to_primary_jellyfin", lambda *a, **kw: counts.__setitem__("belongs", counts["belongs"] + 1) or orig_belongs(*a, **kw))

    client = TestClient(create_app(testing=True))
    resp = client.get("/status")
    assert resp.status_code == 200
    assert resp.json()["playing"] is True
    assert ALICE_UID not in resp.text
    assert 1 <= counts["status"] <= 4
    assert counts["attr"] == counts["status"]
    assert counts["belongs"] == (counts["status"] if expect_origin_checks else 0)
    assert len(player_probes) == (1 + counts["status"] if expect_origin_checks else 1)

    for playing in (True, False) if expect_attributed else (True,):
        playing_flag[0] = playing
        counts.update({"status": 0, "attr": 0, "belongs": 0})
        player_probes.clear()
        jf_resp = client.get("/integrations/jellyfin/status")
        assert jf_resp.status_code == 200
        assert jf_resp.json()["active_cast_user_attributed"] is (expect_attributed and playing)
        assert counts == {"status": 1, "attr": 1, "belongs": 1 if expect_origin_checks else 0}
        assert len(player_probes) == (1 if expect_origin_checks else 0)


def test_configured_url_lock_safe_and_status_reentrancy_guard(isolated_env) -> None:
    """configured_server_url() is lock-safe/non-reentrant and status() guards reentrant providers."""
    monkeypatch = isolated_env
    _configure_receiver(monkeypatch, enabled=True, server_url=f"  {PRIMARY_URL}  ")
    orig_status = jellyfin_receiver.status
    status = Mock(wraps=jellyfin_receiver.status)
    monkeypatch.setattr(jellyfin_receiver, "status", status)

    assert jellyfin_receiver.configured_server_url() == PRIMARY_URL
    assert jellyfin_service._active_configured_server_url() == PRIMARY_URL
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", False)
    assert jellyfin_receiver.configured_server_url() == ""
    assert jellyfin_service._active_configured_server_url() == ""

    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    started, finished = threading.Event(), threading.Event()
    observed: list[str] = []

    def reader() -> None:
        started.set()
        observed.append(jellyfin_receiver.configured_server_url())
        finished.set()

    with jellyfin_receiver._LOCK:
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        assert started.wait(2.0) and not finished.wait(0.05)
        jellyfin_receiver._STATUS["server_url"] = "http://127.0.0.1:8097"
    assert finished.wait(2.0)
    t.join(timeout=2.0)
    assert observed == ["http://127.0.0.1:8097"]

    status.assert_not_called()
    monkeypatch.setattr(jellyfin_receiver, "status", orig_status)
    _configure_receiver(monkeypatch)
    provider_calls = 0

    def reentrant_provider(_st=None) -> bool:
        nonlocal provider_calls
        provider_calls += 1
        assert jellyfin_receiver.status()["active_cast_user_attributed"] is False
        return True

    monkeypatch.setattr(jellyfin_receiver, "_ATTRIBUTION_STATUS_PROVIDER", reentrant_provider)
    assert jellyfin_receiver.status()["active_cast_user_attributed"] is True
    assert provider_calls == 1


@pytest.mark.parametrize(
    ("cfg", "now_item", "expected"),
    [
        pytest.param({}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "provider": "jellyfin"}, True, id="primary_jf"),
        pytest.param({}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "provider": "emby"}, True, id="primary_emby"),
        pytest.param({}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "provider": "other"}, True, id="primary_other"),
        pytest.param({}, {"url": f"{PRIMARY_URL}/Videos/1/stream"}, True, id="primary_omitted_provider"),
        pytest.param({}, {"url": "https://jellyfin.invalid/item/1", "provider": "jellyfin"}, True, id="primary_sentinel"),
        pytest.param({"server_url": "http://jf.example"}, {"url": "http://jf.example:80/Videos/1/stream", "provider": "jellyfin"}, True, id="default_port"),
        pytest.param({}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "provider": "plex"}, False, id="provider_plex"),
        pytest.param({}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "provider": "youtube"}, False, id="provider_youtube"),
        pytest.param({}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "plex_item_id": "p1"}, False, id="implicit_plex"),
        pytest.param({}, {"url": "https://plex.invalid/item"}, False, id="plex_sentinel"),
        pytest.param({}, {"url": "rtsp://127.0.0.1:8554/live", "provider": "jellyfin"}, False, id="non_http_rtsp"),
        pytest.param({"auth_mode": "user_login", "api_key": "", "authenticated": True}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "provider": "jellyfin"}, False, id="user_login"),
        pytest.param({}, {"url": f"{OTHER_URL}/Videos/1/stream", "provider": "jellyfin"}, False, id="mismatched_host"),
        pytest.param({}, {"url": "http://127.0.0.1:8097/Videos/1/stream", "provider": "jellyfin"}, False, id="mismatched_port"),
        pytest.param({}, {"url": "https://127.0.0.1:8096/Videos/1/stream", "provider": "jellyfin"}, False, id="mismatched_scheme"),
        pytest.param({}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "provider": "jellyfin", "browse_server_id": "srv_custom"}, False, id="custom_browse_id"),
        pytest.param({}, {"url": "https://jellyfin.invalid/srv_custom/1", "browse_server_id": "jf_primary"}, False, id="conflicting_server"),
        pytest.param({}, {"url": "http://[bad"}, False, id="invalid_url"),
        pytest.param({}, {"url": "/Videos/ep-1/stream"}, False, id="relative_url"),
        pytest.param({"api_key": ""}, {"url": f"{PRIMARY_URL}/Videos/1/stream"}, False, id="no_shared_key"),
        pytest.param({"server_url": "http://jf.example:bad"}, {"url": "https://jellyfin.invalid/item/1"}, False, id="invalid_config"),
        pytest.param({}, {"url": "https://jellyfin.invalid/srv_custom/1", "provider": "jellyfin"}, False, id="custom_sentinel"),
        pytest.param({}, {"url": "https://jellyfin.invalid/external/1", "provider": "jellyfin"}, False, id="external_sentinel"),
        pytest.param({"server_url": ""}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "provider": "jellyfin"}, False, id="unknown_cfg_explicit"),
        pytest.param({"server_url": ""}, {"url": "https://jellyfin.invalid/item/1", "provider": "jellyfin"}, False, id="unknown_cfg_sentinel"),
        pytest.param({"enabled": False}, {"url": f"{PRIMARY_URL}/Videos/1/stream", "provider": "jellyfin"}, False, id="disabled_explicit"),
    ],
)
def test_attribution_matrix(isolated_env, cfg: dict, now_item: dict, expected: bool) -> None:
    """Verify legitimate casts vs provider, origin, custom-server, and unknown-config rejections."""
    monkeypatch = isolated_env
    _configure_receiver(monkeypatch, **cfg)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    item = {"jellyfin_item_id": "ep-1", "jellyfin_controlling_user_id": ALICE_UID, **now_item}
    state.NOW_PLAYING = dict(item)
    assert bool(jellyfin_service._watch_attribution_user_id(item)) is expected
    assert jellyfin_receiver.status()["active_cast_user_attributed"] is expected


def test_heartbeat_progress_and_stopped_never_call_status(isolated_env) -> None:
    """Heartbeat, progress, stopped, and watch sync avoid status() and isolate servers/unknown config."""
    monkeypatch = isolated_env
    status = Mock(wraps=jellyfin_receiver.status)
    monkeypatch.setattr(jellyfin_receiver, "status", status)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", lambda _k: {"pause": False, "time-pos": 120.0, "duration": 600.0})
    posted: list[str] = []
    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", lambda req, timeout=5: posted.append(req.full_url) or io.BytesIO(b"{}"))

    primary = {
        "url": f"{PRIMARY_URL}/Videos/ep-1/stream?Static=true&PlaySessionId=ps-1",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-1",
        "jellyfin_play_session_id": "ps-1",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    state.NOW_PLAYING = dict(primary)
    state.SESSION_STATE = "playing"
    assert jellyfin_service.progress_snapshot()["ItemId"] == "ep-1"
    assert jellyfin_service.stopped_snapshot_from_now(primary, position_sec=120.0, duration_sec=600.0)["ItemId"] == "ep-1"

    for foreign in (
        {"url": "http://[bad", "provider": "jellyfin", "jellyfin_item_id": "malformed"},
        {"url": f"{OTHER_URL}/Videos/ep-2/stream", "provider": "jellyfin", "browse_server_id": "srv_custom", "jellyfin_item_id": "ep-2"},
        {"url": f"{OTHER_URL}/Videos/ep-3/stream", "provider": "jellyfin", "jellyfin_item_id": "ep-3"},
        {"url": f"{PRIMARY_URL}/Videos/ep-4/stream", "provider": "plex", "jellyfin_item_id": "ep-4"},
    ):
        state.NOW_PLAYING = dict(foreign)
        assert jellyfin_service.progress_snapshot() is None
        assert jellyfin_service.stopped_snapshot_from_now(foreign, position_sec=10.0) is None

    state.NOW_PLAYING = dict(primary)
    for fn in ("_ensure_authentication", "_ensure_registration", "_ensure_control_socket", "_maybe_retry_detection"):
        monkeypatch.setattr(jellyfin_receiver, fn, lambda: None)

    waited: list[float] = []
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda timeout: (waited.append(timeout) or stop.set() or True))
    jellyfin_receiver._heartbeat_worker(stop)
    assert waited == [5]
    assert any("/Sessions/Playing/Progress" in u for u in posted)
    assert any(f"/UserItems/ep-1/UserData?userId={ALICE_UID}" in u for u in posted)

    posted.clear()
    assert jellyfin_service.sync_user_watch_stopped(
        primary, {"ItemId": "ep-1", "PlaySessionId": "ps-1", "PositionTicks": 6_000_000_000, "RunTimeTicks": 6_000_000_000}
    ) == {"ok": True, "marked_played": True}
    assert any(f"/Users/{ALICE_UID}/PlayedItems/ep-1" in u for u in posted)

    _configure_receiver(monkeypatch, enabled=True, running=True, server_url="")
    provider_called: list[int] = []
    monkeypatch.setattr(jellyfin_receiver, "_PROGRESS_PROVIDER", lambda: provider_called.append(1) or {})
    assert jellyfin_receiver.send_progress_once() == {"ok": False, "reason": "no_server_url"}
    assert provider_called == []
    status.assert_not_called()
