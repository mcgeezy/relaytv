# SPDX-License-Identifier: GPL-3.0-only
"""Focused tests for non-reentrant Jellyfin status, attribution guards, and origin isolation."""

from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

from relaytv_app import discovery_mdns, player, routes, state
from relaytv_app.config import runtime_config
from relaytv_app.integrations import browse_service, jellyfin_receiver, jellyfin_service
from relaytv_app.main import create_app


ALICE_UID = "0123456789abcdef0123456789abcdef"
PRIMARY_URL = "http://127.0.0.1:8096"
OTHER_URL = "http://192.168.1.99:8096"


class _FakeHttpResponse:
    def __init__(self, payload: object = b"{}") -> None:
        if isinstance(payload, (dict, list)):
            self._body = json.dumps(payload).encode("utf-8")
        elif isinstance(payload, str):
            self._body = payload.encode("utf-8")
        else:
            self._body = bytes(payload)

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _configure_primary_receiver(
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
    monkeypatch.setattr(jellyfin_receiver, "_API_KEY", api_key)
    monkeypatch.setattr(jellyfin_receiver, "_AUTH_MODE", auth_mode)
    monkeypatch.setattr(jellyfin_receiver, "_ACCESS_TOKEN", "user-tok" if authenticated else "")
    monkeypatch.setattr(jellyfin_receiver, "_AUTH_USER_ID", ALICE_UID if authenticated else "")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", enabled)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "running", running)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", server_url)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "device_id", "relaytv-living")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "device_name", "Living Room")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "auth_mode", auth_mode)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "api_key_configured", bool(api_key))
    monkeypatch.setitem(jellyfin_receiver._STATUS, "authenticated", authenticated)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "auth_user_id", ALICE_UID if authenticated else "")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "heartbeat_sec", 5)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_user_watch_sync_ok", None)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_user_watch_sync_ts", None)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_user_watch_sync_error", None)
    runtime_config.set_value("RELAYTV_JELLYFIN_USER_ID", "")
    runtime_config.set_value("RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION", "initiating_user")


def _isolate_state(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue())
    monkeypatch.setattr(state, "HISTORY", [])
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(state, "SESSION_POSITION", None, raising=False)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None, raising=False)
    state.load_settings()


def _stub_status_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    playing_flag: list[bool],
    is_playing_calls: list[int],
) -> None:
    def spy_is_playing() -> bool:
        is_playing_calls.append(1)
        return bool(playing_flag[0])

    monkeypatch.setattr(player, "is_playing", spy_is_playing)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda keys: {
            "pause": False,
            "volume": 80.0,
            "mute": False,
            "time-pos": 42.0,
            "duration": 600.0,
        },
    )
    monkeypatch.setattr(
        routes,
        "_runtime_capabilities",
        lambda playing=False: {
            "player_backend": "mpv",
            "backend_ready": True,
            "ipc_socket_exists": True,
        },
    )
    monkeypatch.setattr(
        discovery_mdns,
        "status",
        lambda: {"active": False, "service_type": ""},
    )
    monkeypatch.setattr(
        browse_service,
        "load_servers_store",
        lambda: {"version": 1, "servers": []},
    )


def test_real_get_status_during_live_direct_jellyfin_playback_is_bounded_and_nonreentrant(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Real GET /status during live direct HTTP Jellyfin playback must never recurse or probe mpv from attribution."""
    _isolate_state(monkeypatch, tmp_path)
    _configure_primary_receiver(monkeypatch)

    state.NOW_PLAYING = {
        "url": f"{PRIMARY_URL}/Videos/ep-direct-1/stream?Static=true",
        "title": "Direct Live Episode",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-direct-1",
    }
    state.SESSION_STATE = "playing"

    playing_flag = [True]
    is_playing_calls: list[int] = []
    _stub_status_runtime(monkeypatch, playing_flag=playing_flag, is_playing_calls=is_playing_calls)

    status_calls = 0
    orig_status = jellyfin_receiver.status

    def spy_status():
        nonlocal status_calls
        status_calls += 1
        return orig_status()

    attr_calls = 0
    orig_attr = jellyfin_receiver._ATTRIBUTION_STATUS_PROVIDER

    def spy_attr(st=None):
        nonlocal attr_calls
        attr_calls += 1
        return orig_attr(st)

    belongs_calls = 0
    orig_belongs = jellyfin_service._belongs_to_primary_jellyfin

    def spy_belongs(*args, **kwargs):
        nonlocal belongs_calls
        belongs_calls += 1
        return orig_belongs(*args, **kwargs)

    monkeypatch.setattr(jellyfin_receiver, "status", spy_status)
    monkeypatch.setattr(jellyfin_receiver, "_ATTRIBUTION_STATUS_PROVIDER", spy_attr)
    monkeypatch.setattr(jellyfin_service, "_belongs_to_primary_jellyfin", spy_belongs)

    client = TestClient(create_app(testing=True))

    resp = client.get("/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["playing"] is True
    assert body["jellyfin_enabled"] is True

    # Bounded non-recursive calls: routes/status (1) + browse_service.status_summary (2).
    assert 1 <= status_calls <= 4, f"unexpected receiver.status calls during GET /status: {status_calls}"
    assert attr_calls == status_calls
    # Direct playback has no controlling user -> zero origin checks & zero attribution player probes.
    assert belongs_calls == 0
    assert len(is_playing_calls) == 1

    # Direct /integrations/jellyfin/status also stays strictly single-pass with zero player probes.
    status_calls = 0
    attr_calls = 0
    belongs_calls = 0
    is_playing_calls.clear()

    jf_resp = client.get("/integrations/jellyfin/status")
    assert jf_resp.status_code == 200
    jf_body = jf_resp.json()
    assert jf_body["active_cast_user_attributed"] is False
    assert status_calls == 1
    assert attr_calls == 1
    assert belongs_calls == 0
    assert is_playing_calls == []


def test_real_get_status_during_genuine_cast_playback_preserves_attribution_with_bounded_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Real GET /status and /integrations/jellyfin/status during genuine HTTP cast playback stay bounded."""
    _isolate_state(monkeypatch, tmp_path)
    _configure_primary_receiver(monkeypatch)

    state.NOW_PLAYING = {
        "url": f"{PRIMARY_URL}/Videos/ep-cast-1/stream?Static=true&PlaySessionId=ps-cast-1",
        "title": "Cast Episode",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-cast-1",
        "jellyfin_play_session_id": "ps-cast-1",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    state.SESSION_STATE = "playing"

    playing_flag = [True]
    is_playing_calls: list[int] = []
    _stub_status_runtime(monkeypatch, playing_flag=playing_flag, is_playing_calls=is_playing_calls)

    status_calls = 0
    orig_status = jellyfin_receiver.status

    def spy_status():
        nonlocal status_calls
        status_calls += 1
        return orig_status()

    attr_calls = 0
    orig_attr = jellyfin_receiver._ATTRIBUTION_STATUS_PROVIDER

    def spy_attr(st=None):
        nonlocal attr_calls
        attr_calls += 1
        return orig_attr(st)

    monkeypatch.setattr(jellyfin_receiver, "status", spy_status)
    monkeypatch.setattr(jellyfin_receiver, "_ATTRIBUTION_STATUS_PROVIDER", spy_attr)

    client = TestClient(create_app(testing=True))

    resp = client.get("/status")
    assert resp.status_code == 200
    assert resp.json()["playing"] is True
    assert ALICE_UID not in resp.text
    assert 1 <= status_calls <= 4
    assert attr_calls == status_calls
    # One probe from routes/status + one per top-level status() attribution check (bounded, never 600+).
    assert len(is_playing_calls) == 1 + status_calls

    status_calls = 0
    attr_calls = 0
    is_playing_calls.clear()

    jf_resp = client.get("/integrations/jellyfin/status")
    assert jf_resp.status_code == 200
    assert jf_resp.json()["active_cast_user_attributed"] is True
    assert status_calls == 1
    assert attr_calls == 1
    assert len(is_playing_calls) == 1

    # When playback stops, active_cast_user_attributed flips to False without recursion.
    playing_flag[0] = False
    status_calls = 0
    attr_calls = 0
    is_playing_calls.clear()

    jf_stopped = client.get("/integrations/jellyfin/status")
    assert jf_stopped.status_code == 200
    assert jf_stopped.json()["active_cast_user_attributed"] is False
    assert status_calls == 1
    assert attr_calls == 1
    assert len(is_playing_calls) == 1


def test_controlling_user_checked_before_attribution_work_and_player_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Missing or invalid controlling user short-circuits before mode, origin, status, and player checks."""
    _isolate_state(monkeypatch, tmp_path)
    _configure_primary_receiver(monkeypatch)

    mode_calls = 0
    belongs_calls = 0
    status_calls = 0
    player_calls = 0

    orig_mode = jellyfin_service.cast_watch_attribution_mode
    orig_belongs = jellyfin_service._belongs_to_primary_jellyfin
    orig_status = jellyfin_receiver.status

    def spy_mode():
        nonlocal mode_calls
        mode_calls += 1
        return orig_mode()

    def spy_belongs(*args, **kwargs):
        nonlocal belongs_calls
        belongs_calls += 1
        return orig_belongs(*args, **kwargs)

    def spy_status():
        nonlocal status_calls
        status_calls += 1
        return orig_status()

    def spy_is_playing():
        nonlocal player_calls
        player_calls += 1
        return True

    monkeypatch.setattr(jellyfin_service, "cast_watch_attribution_mode", spy_mode)
    monkeypatch.setattr(jellyfin_service, "_belongs_to_primary_jellyfin", spy_belongs)
    monkeypatch.setattr(jellyfin_receiver, "status", spy_status)
    monkeypatch.setattr(player, "is_playing", spy_is_playing)

    server_status = {
        "enabled": True,
        "server_url": PRIMARY_URL,
        "auth_mode": "shared_api_key",
        "control_auth_source": "api_key",
    }

    for now_case in (
        None,
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream?Static=true",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
        },
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream?Static=true",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": "not-a-guid",
        },
    ):
        state.NOW_PLAYING = now_case
        assert jellyfin_service._watch_attribution_user_id(now_case, server_status=server_status) == ""
        assert jellyfin_service.active_cast_user_attributed(server_status) is False

    assert mode_calls == 0
    assert belongs_calls == 0
    assert status_calls == 0
    assert player_calls == 0


def test_configured_server_url_accessor_is_lock_safe_nonreentrant_and_respects_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """configured_server_url() reads _STATUS under _LOCK without ever calling status()."""
    _configure_primary_receiver(monkeypatch, enabled=True, server_url=f"  {PRIMARY_URL}  ")

    status_calls = 0

    def fail_status():
        nonlocal status_calls
        status_calls += 1
        raise AssertionError("status() must not be called by configured URL accessor")

    monkeypatch.setattr(jellyfin_receiver, "status", fail_status)

    assert jellyfin_receiver.configured_server_url() == PRIMARY_URL
    assert jellyfin_service._active_configured_server_url() == PRIMARY_URL
    assert (
        jellyfin_service._belongs_to_primary_jellyfin(
            {"url": f"{PRIMARY_URL}/Videos/ep-1/stream", "jellyfin_item_id": "ep-1"}
        )
        is True
    )
    assert (
        jellyfin_service._belongs_to_primary_jellyfin(
            {"url": f"{OTHER_URL}/Videos/ep-1/stream", "jellyfin_item_id": "ep-1"}
        )
        is False
    )
    assert status_calls == 0

    # Disabled receiver returns empty configured URL even when server_url string is still present.
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", False)
    assert jellyfin_receiver.configured_server_url() == ""
    assert jellyfin_service._active_configured_server_url() == ""

    # Lock-safety proof: accessor blocks cleanly while _LOCK is held and observes the updated URL on release.
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    started = threading.Event()
    finished = threading.Event()
    observed: list[str] = []

    def reader() -> None:
        started.set()
        observed.append(jellyfin_receiver.configured_server_url())
        finished.set()

    with jellyfin_receiver._LOCK:
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        assert started.wait(2.0)
        assert not finished.wait(0.05)
        jellyfin_receiver._STATUS["server_url"] = "http://127.0.0.1:8097"

    assert finished.wait(2.0)
    t.join(timeout=2.0)
    assert observed == ["http://127.0.0.1:8097"]
    assert status_calls == 0


def test_status_reentrancy_guard_bounds_reentrant_attribution_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even a misbehaving attribution provider calling status() cannot trigger recursion."""
    _configure_primary_receiver(monkeypatch)
    provider_calls = 0

    def reentrant_provider(_st=None) -> bool:
        nonlocal provider_calls
        provider_calls += 1
        nested = jellyfin_receiver.status()
        assert nested["active_cast_user_attributed"] is False
        return True

    monkeypatch.setattr(jellyfin_receiver, "_ATTRIBUTION_STATUS_PROVIDER", reentrant_provider)
    out = jellyfin_receiver.status()
    assert out["active_cast_user_attributed"] is True
    assert provider_calls == 1


def test_attribution_preserves_genuine_casts_and_known_provider_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Genuine primary casts attribute cleanly; known non-Jellyfin/Emby providers never attribute."""
    _isolate_state(monkeypatch, tmp_path)
    _configure_primary_receiver(monkeypatch, server_url=PRIMARY_URL)
    monkeypatch.setattr(player, "is_playing", lambda: True)

    valid_cases = [
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream?Static=true",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": f"{PRIMARY_URL}/Videos/ep-2/stream?Static=true",
            "provider": "emby",
            "jellyfin_item_id": "ep-2",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": f"{PRIMARY_URL}/Videos/ep-3/stream?Static=true",
            "provider": "other",
            "jellyfin_item_id": "ep-3",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": f"{PRIMARY_URL}/Videos/ep-4/stream?Static=true",
            "jellyfin_item_id": "ep-4",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": "https://jellyfin.invalid/item/ep-5",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-5",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": "https://jellyfin.invalid/jf_primary/ep-6",
            "provider": "jellyfin",
            "browse_server_id": "jf_primary",
            "jellyfin_item_id": "ep-6",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
    ]
    for now_item in valid_cases:
        state.NOW_PLAYING = dict(now_item)
        assert jellyfin_service._watch_attribution_user_id(now_item) == ALICE_UID
        assert jellyfin_receiver.status()["active_cast_user_attributed"] is True

    # Default port equivalence (http://jf.local vs http://jf.local:80).
    _configure_primary_receiver(monkeypatch, server_url="http://jf.local")
    port_equiv_item = {
        "url": "http://jf.local:80/Videos/ep-port/stream",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-port",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    state.NOW_PLAYING = dict(port_equiv_item)
    assert jellyfin_service._watch_attribution_user_id(port_equiv_item) == ALICE_UID
    assert jellyfin_receiver.status()["active_cast_user_attributed"] is True

    # Known non-Jellyfin/Emby providers, non-Jellyfin sentinels, and non-HTTP schemes never attribute.
    _configure_primary_receiver(monkeypatch, server_url=PRIMARY_URL)
    rejected_cases = [
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream",
            "provider": "plex",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream",
            "provider": "youtube",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream",
            "provider": "iptv",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream",
            "provider": "upload",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": "https://plex.invalid/item",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": "https://iptv.invalid/src/ch-1",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": "rtsp://127.0.0.1:8554/live",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": "file:///tmp/movie.mkv",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream",
            "plex_item_id": "plex-99",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
    ]
    for now_item in rejected_cases:
        state.NOW_PLAYING = dict(now_item)
        assert jellyfin_service._watch_attribution_user_id(now_item) == "", f"unexpectedly attributed {now_item}"
        assert jellyfin_receiver.status()["active_cast_user_attributed"] is False

    # user_login mode never attributes initiating cast user.
    _configure_primary_receiver(
        monkeypatch,
        server_url=PRIMARY_URL,
        auth_mode="user_login",
        api_key="",
        authenticated=True,
    )
    state.NOW_PLAYING = dict(valid_cases[0])
    assert jellyfin_service._watch_attribution_user_id(valid_cases[0]) == ""
    assert jellyfin_receiver.status()["active_cast_user_attributed"] is False


def test_attribution_rejects_explicit_unverified_mismatched_custom_and_unknown_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Explicit unverified origins, mismatched origins, custom servers, and unknown config never attribute."""
    _isolate_state(monkeypatch, tmp_path)
    _configure_primary_receiver(monkeypatch, server_url=PRIMARY_URL)
    monkeypatch.setattr(player, "is_playing", lambda: True)

    http_calls: list[str] = []
    monkeypatch.setattr(
        jellyfin_receiver._urlrequest,
        "urlopen",
        lambda req, timeout=5: http_calls.append(req.full_url) or _FakeHttpResponse({}),
    )

    mismatched_and_custom = [
        # Mismatched host
        {
            "url": f"{OTHER_URL}/Videos/ep-1/stream",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        # Mismatched port
        {
            "url": "http://127.0.0.1:8097/Videos/ep-1/stream",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        # Mismatched scheme
        {
            "url": "https://127.0.0.1:8096/Videos/ep-1/stream",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        # Custom browse server ID even with matching URL
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream",
            "provider": "jellyfin",
            "browse_server_id": "srv_custom_jf",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        # Custom sentinel URL
        {
            "url": "https://jellyfin.invalid/srv_custom_jf/ep-1",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        # External browse server / sentinel
        {
            "url": f"{PRIMARY_URL}/Videos/ep-1/stream",
            "provider": "jellyfin",
            "browse_server_id": "external",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
        {
            "url": "https://jellyfin.invalid/external/ep-1",
            "provider": "jellyfin",
            "jellyfin_item_id": "ep-1",
            "jellyfin_controlling_user_id": ALICE_UID,
        },
    ]

    for now_item in mismatched_and_custom:
        state.NOW_PLAYING = dict(now_item)
        assert jellyfin_service._watch_attribution_user_id(now_item) == ""
        assert jellyfin_receiver.status()["active_cast_user_attributed"] is False
        assert jellyfin_service.sync_user_watch_start(now_item, {"ItemId": "ep-1"}) is None
        assert (
            jellyfin_service.sync_user_watch_progress(
                now_item, {"ItemId": "ep-1", "PositionTicks": 50_000_000}
            )
            is None
        )
        assert (
            jellyfin_service.sync_user_watch_stopped(
                now_item, {"ItemId": "ep-1", "PositionTicks": 50_000_000}
            )
            is None
        )

    # Unknown config: enabled=True with empty server_url -> explicit origin & sentinel must NOT attribute.
    _configure_primary_receiver(monkeypatch, enabled=True, running=True, server_url="")
    explicit_item = {
        "url": f"{PRIMARY_URL}/Videos/ep-1/stream",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-1",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    sentinel_item = {
        "url": "https://jellyfin.invalid/item/ep-1",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-1",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    for unknown_item in (explicit_item, sentinel_item):
        state.NOW_PLAYING = dict(unknown_item)
        assert jellyfin_service._watch_attribution_user_id(unknown_item) == ""
        assert (
            jellyfin_service._watch_attribution_user_id(
                unknown_item,
                server_status={
                    "enabled": True,
                    "server_url": "",
                    "auth_mode": "shared_api_key",
                    "control_auth_source": "api_key",
                },
            )
            == ""
        )
        assert jellyfin_receiver.status()["active_cast_user_attributed"] is False

    # Disabled receiver with non-empty server_url must NOT attribute either.
    _configure_primary_receiver(monkeypatch, enabled=False, running=False, server_url=PRIMARY_URL)
    for disabled_item in (explicit_item, sentinel_item):
        state.NOW_PLAYING = dict(disabled_item)
        assert jellyfin_service._watch_attribution_user_id(disabled_item) == ""
        assert jellyfin_receiver.status()["active_cast_user_attributed"] is False

    assert http_calls == []


def test_heartbeat_progress_and_stopped_never_call_status_and_isolate_primary_custom_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Heartbeat, progress, stopped, and user-watch sync never invoke receiver.status() and isolate servers."""
    _isolate_state(monkeypatch, tmp_path)
    _configure_primary_receiver(monkeypatch, server_url=PRIMARY_URL)

    status_calls = 0

    def fail_status():
        nonlocal status_calls
        status_calls += 1
        raise AssertionError("receiver.status() must not be called on heartbeat/progress/stopped paths")

    monkeypatch.setattr(jellyfin_receiver, "status", fail_status)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda keys: {"pause": False, "time-pos": 120.0, "duration": 600.0},
    )

    posted_urls: list[str] = []
    monkeypatch.setattr(
        jellyfin_receiver._urlrequest,
        "urlopen",
        lambda req, timeout=5: posted_urls.append(f"{req.get_method()} {req.full_url}")
        or _FakeHttpResponse({}),
    )

    primary_cast = {
        "url": f"{PRIMARY_URL}/Videos/ep-1/stream?Static=true&PlaySessionId=ps-1",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-1",
        "jellyfin_play_session_id": "ps-1",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    primary_direct = {
        "url": f"{PRIMARY_URL}/Videos/ep-2/stream?Static=true",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-2",
    }
    custom_server_item = {
        "url": f"{OTHER_URL}/Videos/ep-3/stream?Static=true",
        "provider": "jellyfin",
        "browse_server_id": "srv_custom",
        "jellyfin_item_id": "ep-3",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    mismatched_origin_item = {
        "url": f"{OTHER_URL}/Videos/ep-4/stream?Static=true",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-4",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    plex_item = {
        "url": f"{PRIMARY_URL}/Videos/ep-5/stream",
        "provider": "plex",
        "jellyfin_item_id": "ep-5",
        "jellyfin_controlling_user_id": ALICE_UID,
    }

    # 1) Progress snapshots & stopped snapshots: primary allowed, custom/mismatched/plex rejected, 0 status() calls.
    state.NOW_PLAYING = dict(primary_direct)
    state.SESSION_STATE = "playing"
    prog_primary = jellyfin_service.progress_snapshot()
    assert prog_primary is not None and prog_primary["ItemId"] == "ep-2"
    stop_primary = jellyfin_service.stopped_snapshot_from_now(
        primary_direct, position_sec=120.0, duration_sec=600.0
    )
    assert stop_primary is not None and stop_primary["ItemId"] == "ep-2"

    for foreign_item in (custom_server_item, mismatched_origin_item, plex_item):
        state.NOW_PLAYING = dict(foreign_item)
        assert jellyfin_service.progress_snapshot() is None
        assert (
            jellyfin_service.stopped_snapshot_from_now(
                foreign_item, position_sec=120.0, duration_sec=600.0
            )
            is None
        )

    # 2) Heartbeat worker single tick during live cast playback (includes send_progress_once + user watch hook).
    state.NOW_PLAYING = dict(primary_cast)
    state.SESSION_STATE = "playing"
    monkeypatch.setattr(jellyfin_receiver, "_ensure_authentication", lambda: None)
    monkeypatch.setattr(jellyfin_receiver, "_ensure_registration", lambda: None)
    monkeypatch.setattr(jellyfin_receiver, "_ensure_control_socket", lambda: None)
    monkeypatch.setattr(jellyfin_receiver, "_maybe_retry_detection", lambda: None)

    waited_intervals: list[float] = []

    class _OneShotStop:
        def __init__(self) -> None:
            self._stopped = False

        def is_set(self) -> bool:
            return self._stopped

        def wait(self, timeout: float) -> bool:
            waited_intervals.append(timeout)
            self._stopped = True
            return True

    jellyfin_receiver._heartbeat_worker(_OneShotStop())
    assert waited_intervals == [5]
    assert any("/Sessions/Playing/Progress" in u for u in posted_urls)
    assert any(f"/UserItems/ep-1/UserData?userId={ALICE_UID}" in u for u in posted_urls)

    # 3) Stopped watch sync for genuine primary cast succeeds without calling status().
    posted_urls.clear()
    res_stop = jellyfin_service.sync_user_watch_stopped(
        primary_cast,
        {
            "ItemId": "ep-1",
            "PlaySessionId": "ps-1",
            "PositionTicks": 6_000_000_000,
            "RunTimeTicks": 6_000_000_000,
        },
    )
    assert res_stop == {"ok": True, "marked_played": True}
    assert any(f"/Users/{ALICE_UID}/PlayedItems/ep-1" in u for u in posted_urls)

    # 4) Unknown config (enabled=True, running=True, server_url=""): send_progress_once short-circuits cleanly.
    _configure_primary_receiver(monkeypatch, enabled=True, running=True, server_url="")
    provider_invoked = []
    orig_provider = jellyfin_receiver._PROGRESS_PROVIDER
    monkeypatch.setattr(
        jellyfin_receiver,
        "_PROGRESS_PROVIDER",
        lambda: provider_invoked.append(1) or orig_provider(),
    )
    posted_urls.clear()
    unknown_prog = jellyfin_receiver.send_progress_once()
    assert unknown_prog == {"ok": False, "reason": "no_server_url"}
    assert provider_invoked == []
    assert posted_urls == []

    assert status_calls == 0
