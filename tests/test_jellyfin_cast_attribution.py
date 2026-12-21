# SPDX-License-Identifier: GPL-3.0-only
"""Phase 4 tests: Shared Jellyfin cast caller authorization & watch-state attribution."""

from __future__ import annotations

import json
import threading
import urllib.error
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from relaytv_app import peers, playback_service, player, public_media, state, video_profile
from relaytv_app.config import normalize_jellyfin_cast_watch_attribution, runtime_config
from relaytv_app.integrations import (
    jellyfin_receiver,
    jellyfin_service,
    jellyfin_ws,
    seerr_service,
    seerr_sessions,
)
from relaytv_app.integrations.seerr_client import SeerrJsonResponse
from relaytv_app.main import create_app
from relaytv_app.routes.jellyfin import JellyfinCommandReq


ALICE_UID = "0123456789abcdef0123456789abcdef"
BOB_UID = "fedcba9876543210fedcba9876543210"
LOCAL_UID = "11111111222233334444555555555555"


class _FakeHttpResponse:
    def __init__(self, payload: object = b""):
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


def _configure_shared_receiver(monkeypatch, *, server_url: str = "http://127.0.0.1:8096") -> None:
    jellyfin_receiver.clear_user_active_cache()
    jellyfin_service.reset_command_state()
    monkeypatch.setattr(jellyfin_receiver, "_API_KEY", "admin-shared-key")
    monkeypatch.setattr(jellyfin_receiver, "_AUTH_MODE", "shared_api_key")
    monkeypatch.setattr(jellyfin_receiver, "_ACCESS_TOKEN", "")
    monkeypatch.setattr(jellyfin_receiver, "_AUTH_USER_ID", "")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "running", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", server_url)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "device_id", "relaytv-living")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "device_name", "Living Room")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "auth_mode", "shared_api_key")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "api_key_configured", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "authenticated", False)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "auth_user_id", "")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_user_watch_sync_ok", None)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_user_watch_sync_ts", None)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_user_watch_sync_error", None)
    runtime_config.set_value("RELAYTV_JELLYFIN_USER_ID", "")
    runtime_config.set_value("RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION", "initiating_user")


def _isolate_state_dir(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue())
    monkeypatch.setattr(state, "HISTORY", [])
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(state, "SESSION_POSITION", None)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    state.load_settings()


def _noop_ui() -> dict:
    return {
        "toast": lambda **kw: None,
        "notification_display_sec": lambda: 5.0,
        "queue_event": lambda event, **kw: None,
        "jellyfin_event": lambda event, **kw: None,
    }


def test_verify_server_user_active_caches_and_rejects_disabled_or_missing(monkeypatch) -> None:
    _configure_shared_receiver(monkeypatch)
    calls: list[str] = []

    def fake_urlopen(req, timeout=5):
        calls.append(f"{req.get_method()} {req.full_url}")
        if ALICE_UID in req.full_url:
            return _FakeHttpResponse({"Id": ALICE_UID, "Name": "Alice", "Policy": {"IsDisabled": False}})
        if BOB_UID in req.full_url:
            return _FakeHttpResponse({"Id": BOB_UID, "Name": "Bob", "Policy": {"IsDisabled": True}})
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)

    assert jellyfin_receiver.verify_server_user_active(ALICE_UID) is True
    # Second call uses TTL cache.
    assert jellyfin_receiver.verify_server_user_active(ALICE_UID) is True
    assert len(calls) == 1

    # Disabled user fails closed.
    assert jellyfin_receiver.verify_server_user_active(BOB_UID) is False
    # Missing user (404) fails closed.
    assert jellyfin_receiver.verify_server_user_active(LOCAL_UID) is False
    # Non-GUID is rejected without even touching the network.
    count_before = len(calls)
    assert jellyfin_receiver.verify_server_user_active("not-a-guid") is False
    assert len(calls) == count_before

    # Generation bump invalidates the cache immediately.
    monkeypatch.setattr(
        jellyfin_receiver, "_CONFIG_GENERATION", jellyfin_receiver.config_generation() + 1
    )
    assert jellyfin_receiver.verify_server_user_active(ALICE_UID) is True
    assert len(calls) == count_before + 1


def test_server_ws_cast_persists_user_strips_public_payloads_and_syncs_watch_state(
    monkeypatch, tmp_path
) -> None:
    _isolate_state_dir(monkeypatch, tmp_path)
    _configure_shared_receiver(monkeypatch)

    http_calls: list[tuple[str, str, bytes]] = []

    def fake_urlopen(req, timeout=5):
        http_calls.append((req.get_method(), req.full_url, bytes(req.data or b"")))
        if f"/Users/{ALICE_UID}" in req.full_url and req.get_method() == "GET":
            return _FakeHttpResponse({"Id": ALICE_UID, "Policy": {"IsDisabled": False}})
        return _FakeHttpResponse({})

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)
    monkeypatch.setattr(jellyfin_receiver, "mark_command", lambda action: None)
    monkeypatch.setattr(jellyfin_receiver, "mark_heartbeat", lambda: None)

    detail_users: list[tuple[str, str]] = []

    def fake_detail(iid, refresh=False, user_id_override=""):
        detail_users.append((iid, user_id_override))
        return {
            "item_id": iid,
            "media_source_id": f"ms-{iid}",
            "video_codec": "h264",
            "video_height": 1080,
            "video_bit_depth": 8,
            "video_bitrate": 8_000_000,
            "audio_streams": [],
            "subtitle_streams": [],
        }

    def fake_metadata(iid, *, token_override="", server_url_override="", user_id_override=""):
        return {
            "title": f"Episode {iid}",
            "channel": "Series · S01",
            "thumbnail": f"http://127.0.0.1:8096/Items/{iid}/Images/Primary",
        }

    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", fake_detail)
    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", fake_metadata)
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": True},
    )
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "recent_jellyfin_stop_matches", lambda **kw: False)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda force=False: None)
    monkeypatch.setattr(jellyfin_service, "emit_playback_start_hint", lambda: None)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    monkeypatch.setattr(playback_service, "suppress_auto_next", lambda sec, **kw: None)

    def fake_play_now(item, **kw):
        now_item = dict(item)
        state.update_session(now_playing=now_item, session_state="playing")
        return now_item

    monkeypatch.setattr(playback_service, "play_now", fake_play_now)
    monkeypatch.setattr(
        playback_service,
        "update_now_playing",
        lambda now: state.update_session(now_playing=dict(now)),
    )

    # Dispatch through the real receiver command sink with server_ws provenance.
    out = jellyfin_receiver.dispatch_command(
        "play",
        {
            "ItemIds": ["ep-1", "ep-2", "ep-3"],
            "PlayCommand": "PlayNow",
            "ControllingUserId": ALICE_UID,
            "PlaySessionId": "ps-alice-1",
        },
        command_source="server_ws",
    )

    assert out["ok"] is True
    assert any(uid == ALICE_UID for _, uid in detail_users)
    assert state.NOW_PLAYING["jellyfin_controlling_user_id"] == ALICE_UID
    assert [q["jellyfin_controlling_user_id"] for q in state.QUEUE] == [ALICE_UID, ALICE_UID]

    # Verify history & interrupt-preserved items retain jellyfin_controlling_user_id.
    state.history_add(dict(state.NOW_PLAYING))
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda prop: 45.0 if prop == "time-pos" else 1200.0)
    preserved = playback_service.preserve_current_to_queue_front(capture_only=True)
    assert preserved is not None
    assert preserved["jellyfin_controlling_user_id"] == ALICE_UID

    # Persist and reload from disk: queue, history, and session all preserve the user ID.
    state.persist_queue()
    state.persist_session()
    state.QUEUE[:] = []
    state.HISTORY[:] = []
    state.NOW_PLAYING = None
    state.load_state_from_disk()

    assert state.NOW_PLAYING["jellyfin_controlling_user_id"] == ALICE_UID
    assert [q["jellyfin_controlling_user_id"] for q in state.QUEUE] == [ALICE_UID, ALICE_UID]
    assert state.HISTORY[0]["jellyfin_controlling_user_id"] == ALICE_UID

    # Public media payloads and peer wire items NEVER leak jellyfin_controlling_user_id.
    public_now = public_media.public_media_item(state.NOW_PLAYING)
    assert "jellyfin_controlling_user_id" not in public_now
    assert "_jellyfin_metadata_user_id" not in public_now
    assert ALICE_UID not in json.dumps(public_now)

    public_queue = public_media.public_media_items(state.QUEUE)
    assert all("jellyfin_controlling_user_id" not in it for it in public_queue)
    assert state.QUEUE[0]["url"].startswith("https://jellyfin.invalid/")
    assert peers.wire_item(state.QUEUE[0]) is None

    direct_wire = peers.wire_item(
        {
            "url": "http://jellyfin.local:8096/Videos/ep-1/stream?Static=true",
            "provider": "jellyfin",
            "title": "Ep 1",
            "jellyfin_controlling_user_id": ALICE_UID,
        }
    )
    assert direct_wire is not None
    assert "jellyfin_controlling_user_id" not in direct_wire
    assert ALICE_UID not in json.dumps(direct_wire)

    # Background queue preference retargeting threads jellyfin_controlling_user_id.
    retarget_users: list[str] = []
    monkeypatch.setattr(
        jellyfin_service,
        "_preferred_indices_for_item",
        lambda iid, user_id_override="", media_source_id="": (
            retarget_users.append(user_id_override) or ("", "")
        ),
    )
    jellyfin_service.retarget_queue_stream_preferences()
    assert retarget_users == [ALICE_UID, ALICE_UID]

    # Watch-state sync: start initializes throttle (no /PlayingItems call), pause/30s sync UserData,
    # and completed stop marks PlayedItems + clears PlaybackPositionTicks.
    http_calls.clear()
    mono = [1000.0]
    monkeypatch.setattr(jellyfin_service.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(player, "is_playing", lambda: True)

    start_payload = {
        "ItemId": "ep-1",
        "MediaSourceId": "ms-ep-1",
        "PlaySessionId": "ps-alice-1",
        "IsPaused": False,
        "PositionTicks": 0,
        "PlayMethod": "DirectStream",
    }
    res_start = jellyfin_service.sync_user_watch_start(state.NOW_PLAYING, start_payload)
    assert res_start == {"ok": True, "initialized": True}
    assert http_calls == []

    # 5s later (same pause state, normal progression): throttled -> no network write.
    http_calls.clear()
    mono[0] = 1005.0
    prog_5s = dict(start_payload, PositionTicks=50_000_000)
    res_5s = jellyfin_service.sync_user_watch_progress(state.NOW_PLAYING, prog_5s)
    assert res_5s == {"ok": True, "throttled": True}
    assert http_calls == []

    # Pause state change at +8s: syncs UserData immediately!
    mono[0] = 1008.0
    prog_paused = dict(start_payload, IsPaused=True, PositionTicks=80_000_000)
    res_pause = jellyfin_service.sync_user_watch_progress(state.NOW_PLAYING, prog_paused)
    assert res_pause == {"ok": True}
    assert len(http_calls) == 1
    assert http_calls[0][0] == "POST"
    assert "/UserItems/ep-1/UserData?" in http_calls[0][1]
    qs = parse_qs(urlsplit(http_calls[0][1]).query)
    assert qs["userId"] == [ALICE_UID]
    assert json.loads(http_calls[0][2].decode("utf-8")) == {"PlaybackPositionTicks": 80_000_000}

    # Status exposes secret-safe attribution diagnostics without raw user IDs.
    st = jellyfin_receiver.status()
    assert st["cast_watch_attribution_mode"] == "initiating_user"
    assert st["active_cast_user_attributed"] is True
    assert st["last_user_watch_sync_ok"] is True
    assert ALICE_UID not in json.dumps(st)

    # >=30s later (same pause state): syncs UserData again!
    http_calls.clear()
    mono[0] = 1040.0
    prog_40s = dict(start_payload, IsPaused=True, PositionTicks=80_000_000)
    res_40s = jellyfin_service.sync_user_watch_progress(state.NOW_PLAYING, prog_40s)
    assert res_40s == {"ok": True}
    assert len(http_calls) == 1
    assert "/UserItems/ep-1/UserData?" in http_calls[0][1]

    # Stop at completion (PositionTicks == RunTimeTicks): POST PlayedItems + zero UserData ticks.
    http_calls.clear()
    stop_payload = {
        "ItemId": "ep-1",
        "MediaSourceId": "ms-ep-1",
        "PlaySessionId": "ps-alice-1",
        "PositionTicks": 12_000_000_000,
        "RunTimeTicks": 12_000_000_000,
    }
    res_stop = jellyfin_service.sync_user_watch_stopped(state.NOW_PLAYING, stop_payload)
    assert res_stop == {"ok": True, "marked_played": True}
    assert not any("/PlayingItems" in u for _, u, _ in http_calls)
    assert any(
        m == "POST" and u.endswith(f"/Users/{ALICE_UID}/PlayedItems/ep-1")
        for m, u, _ in http_calls
    )
    userdata_clears = [
        json.loads(body.decode("utf-8"))
        for m, u, body in http_calls
        if m == "POST" and "/UserItems/ep-1/UserData?" in u
    ]
    assert userdata_clears == [{"PlaybackPositionTicks": 0, "Played": True}]


def test_http_api_rejects_unconfigured_controlling_user_id_override(
    monkeypatch, tmp_path
) -> None:
    """An untrusted HTTP caller on POST /integrations/jellyfin/command must NEVER
    steer a shared admin API key to query another user's library or write their watch state.
    """
    _isolate_state_dir(monkeypatch, tmp_path)
    _configure_shared_receiver(monkeypatch)
    # Local configured catalog user is LOCAL_UID, NOT BOB_UID.
    runtime_config.set_value("RELAYTV_JELLYFIN_USER_ID", LOCAL_UID)

    queried_urls: list[str] = []

    def fake_urlopen(req, timeout=5):
        queried_urls.append(f"{req.get_method()} {req.full_url}")
        return _FakeHttpResponse(
            {
                "Id": "movie-1",
                "Name": "Shared Movie",
                "Type": "Movie",
                "MediaSources": [{"Id": "ms-1", "MediaStreams": []}],
            }
        )

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": True},
    )
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "recent_jellyfin_stop_matches", lambda **kw: False)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda force=False: None)
    monkeypatch.setattr(jellyfin_service, "emit_playback_start_hint", lambda: None)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    monkeypatch.setattr(playback_service, "suppress_auto_next", lambda sec, **kw: None)
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, **kw: (
            state.update_session(now_playing=dict(item), session_state="playing") or dict(item)
        ),
    )
    monkeypatch.setattr(
        playback_service,
        "update_now_playing",
        lambda now: state.update_session(now_playing=dict(now)),
    )

    # Confirm client cannot inject command_source via JellyfinCommandReq.
    assert "command_source" not in JellyfinCommandReq.model_fields

    client = TestClient(create_app(testing=True))
    resp = client.post(
        "/integrations/jellyfin/command",
        json={
            "action": "Play",
            "command_source": "server_ws",
            "payload": {
                "ItemId": "movie-1",
                "PlayCommand": "PlayNow",
                "ControllingUserId": BOB_UID,
            },
        },
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    # BOB_UID must NEVER appear in any Jellyfin API URL or persisted NOW_PLAYING state.
    assert not any(BOB_UID in u for u in queried_urls), f"leaked BOB_UID into {queried_urls}"
    assert "jellyfin_controlling_user_id" not in (state.NOW_PLAYING or {})

    # Attempting user watch-state sync does nothing for BOB_UID.
    queried_urls.clear()
    assert (
        jellyfin_service.sync_user_watch_start(
            state.NOW_PLAYING, {"ItemId": "movie-1", "PositionTicks": 0}
        )
        is None
    )
    assert queried_urls == []

    # Conversely, supplying the already-configured local catalog_user_id IS allowed.
    jellyfin_service.reset_command_state()
    resp_local = client.post(
        "/integrations/jellyfin/command",
        json={
            "action": "Play",
            "payload": {
                "ItemId": "movie-2",
                "PlayCommand": "PlayNow",
                "ControllingUserId": LOCAL_UID,
            },
        },
    )
    assert resp_local.status_code == 200
    assert state.NOW_PLAYING["jellyfin_controlling_user_id"] == LOCAL_UID


def test_seerr_quick_connect_caller_attributes_playback_to_jellyfin_user_id(
    monkeypatch, tmp_path
) -> None:
    _isolate_state_dir(monkeypatch, tmp_path)
    _configure_shared_receiver(monkeypatch)
    seerr_sessions.retire_all()

    class _SeerrConfig:
        enabled = True
        configured = True
        configuration_error = ""
        server_url = "https://seerr.example"
        api_key = ""
        request_mode = "caller_session"
        shared_requests_enabled = False
        request_user_id = None

    class _FakeSeerrClient:
        def __init__(self, config, **kwargs):
            self.kwargs = kwargs

        def request_json_response(self, method, path, **kwargs):
            if path.endswith("/initiate"):
                return SeerrJsonResponse(
                    data={"code": "123456", "secret": "abcdef1234567890"}, status=200
                )
            return SeerrJsonResponse(
                data={
                    "id": 7,
                    "displayName": "Alice",
                    "username": "alice",
                    "jellyfinUserId": ALICE_UID,
                },
                status=200,
                set_cookies=("connect.sid=s%3Acaller-cookie; Path=/; HttpOnly",),
            )

        def get(self, path, **kwargs):
            if path.endswith("/check"):
                return {"authenticated": True}
            return {
                "id": 329865,
                "mediaType": "movie",
                "mediaInfo": {"jellyfinMediaId": "jf-movie-9"},
            }

    cfg = _SeerrConfig()
    monkeypatch.setattr(seerr_sessions.SeerrConfig, "current", lambda: cfg)
    monkeypatch.setattr(seerr_sessions, "SeerrClient", _FakeSeerrClient)
    monkeypatch.setattr(seerr_service.SeerrConfig, "current", lambda: cfg)
    monkeypatch.setattr(seerr_service, "SeerrClient", _FakeSeerrClient)

    started = seerr_sessions.initiate()
    session_id, completed = seerr_sessions.complete(started["flow_id"])
    assert session_id
    # Public identity does not expose the raw Jellyfin GUID; server-side CallerSession retains it.
    assert "jellyfin_user_id" not in completed["identity"]
    resolved_session = seerr_sessions.resolve(session_id)
    assert resolved_session is not None
    assert resolved_session.jellyfin_user_id == ALICE_UID

    monkeypatch.setattr(
        jellyfin_service,
        "validate_external_item",
        lambda iid, **kw: {
            "item_id": iid,
            "media_type": "movie",
            "tmdb_id": 329865,
            "generation": jellyfin_receiver.config_generation(),
        },
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_detail",
        lambda iid, refresh=False, user_id_override="": {
            "item_id": iid,
            "media_source_id": "ms-9",
            "video_codec": "h264",
            "video_height": 1080,
            "video_bit_depth": 8,
            "video_bitrate": 4_000_000,
            "audio_streams": [],
            "subtitle_streams": [],
        },
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_metadata",
        lambda iid, **kw: {"title": "Seerr Movie", "channel": "Movie · 2025"},
    )
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": True},
    )
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "recent_jellyfin_stop_matches", lambda **kw: False)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda force=False: None)
    monkeypatch.setattr(jellyfin_service, "emit_playback_start_hint", lambda: None)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    monkeypatch.setattr(playback_service, "suppress_auto_next", lambda sec, **kw: None)
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, **kw: (
            state.update_session(now_playing=dict(item), session_state="playing") or dict(item)
        ),
    )
    monkeypatch.setattr(
        playback_service,
        "update_now_playing",
        lambda now: state.update_session(now_playing=dict(now)),
    )

    active_user_checks: list[str] = []

    def fake_urlopen(req, timeout=5):
        if req.get_method() == "GET" and f"/Users/{ALICE_UID}" in req.full_url:
            active_user_checks.append(req.full_url)
            return _FakeHttpResponse({"Id": ALICE_UID, "Policy": {"IsDisabled": False}})
        return _FakeHttpResponse({})

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)

    result = seerr_service.playback_action(
        media_type="movie",
        media_id=329865,
        command="play_now",
        session_id=session_id,
    )
    assert result["ok"] is True
    assert len(active_user_checks) == 1
    assert state.NOW_PLAYING["jellyfin_controlling_user_id"] == ALICE_UID
    seerr_sessions.retire_all()


def test_cast_watch_attribution_off_suppresses_user_sync_but_keeps_sessions_intact(
    monkeypatch, tmp_path
) -> None:
    _isolate_state_dir(monkeypatch, tmp_path)
    _configure_shared_receiver(monkeypatch)

    client = TestClient(create_app(testing=True))

    # Invalid value is rejected with 400.
    bad = client.post("/settings", json={"jellyfin_cast_watch_attribution": "invalid_mode"})
    assert bad.status_code == 400

    # Valid "off" persists and publishes to runtime_config.
    good = client.post("/settings", json={"jellyfin_cast_watch_attribution": "off"})
    assert good.status_code == 200
    assert good.json()["settings"]["jellyfin_cast_watch_attribution"] == "off"
    assert "jellyfin_cast_watch_attribution" in good.json()["live_applied"]
    assert runtime_config.snapshot().raw("RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION") == "off"

    now_item = {
        "url": "http://127.0.0.1:8096/Videos/ep-1/stream?static=true",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-1",
        "jellyfin_media_source_id": "ms-1",
        "jellyfin_play_session_id": "ps-1",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    state.NOW_PLAYING = now_item
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda keys: {"pause": False, "time-pos": 120.0, "duration": 600.0},
    )

    seen: list[tuple[str, str]] = []

    def fake_urlopen(req, timeout=5):
        seen.append((req.get_method(), req.full_url))
        return _FakeHttpResponse({})

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)

    # /integrations/jellyfin/status reflects "off" and active_cast_user_attributed=False.
    st_resp = client.get("/integrations/jellyfin/status")
    assert st_resp.status_code == 200
    st = st_resp.json()
    assert st["cast_watch_attribution_mode"] == "off"
    assert st["active_cast_user_attributed"] is False

    # Session reporting (/Sessions/Playing/Progress & /Sessions/Playing/Stopped) still runs,
    # while /Users/{uid}/PlayingItems* is suppressed.
    prog_res = jellyfin_receiver.send_progress_once()
    assert prog_res["ok"] is True
    stop_res = jellyfin_receiver.send_playback_stopped_once(
        {"ItemId": "ep-1", "PositionTicks": 1_200_000_000}
    )
    assert stop_res["ok"] is True
    assert jellyfin_service.sync_user_watch_start(now_item, {"ItemId": "ep-1"}) is None
    assert jellyfin_service.sync_user_watch_stopped(now_item, {"ItemId": "ep-1"}) is None

    assert any("/Sessions/Playing/Progress" in u for _, u in seen)
    assert any("/Sessions/Playing/Stopped" in u for _, u in seen)
    assert not any(
        "/PlayingItems" in u or "/PlayedItems" in u or "/UserData" in u for _, u in seen
    )


def test_ws_worker_passes_server_ws_command_source(monkeypatch) -> None:
    captured: list[tuple[str, dict, str]] = []

    def fake_dispatch(action, payload, *, guard=None, command_source="http_api"):
        captured.append((action, dict(payload), command_source))
        return {"ok": True}

    monkeypatch.setattr(jellyfin_receiver, "dispatch_command", fake_dispatch)
    session = jellyfin_ws._Session(("http://127.0.0.1:8096", "dev-1", "0" * 16))
    session.commands.put_nowait(("play", {"ItemId": "ep-1", "ControllingUserId": ALICE_UID}))

    def run_once():
        # Stop after handling the one queued command.
        orig_dispatch = jellyfin_receiver.dispatch_command

        def dispatch_and_stop(*args, **kwargs):
            try:
                return orig_dispatch(*args, **kwargs)
            finally:
                session.stop.set()

        monkeypatch.setattr(jellyfin_receiver, "dispatch_command", dispatch_and_stop)
        jellyfin_ws._command_worker(session)

    run_once()
    assert captured == [("play", {"ItemId": "ep-1", "ControllingUserId": ALICE_UID}, "server_ws")]


@pytest.mark.parametrize("fallback_status", [404, 405])
def test_user_item_userdata_falls_back_on_404_and_405_for_legacy_jellyfin_and_emby(
    monkeypatch, fallback_status: int
) -> None:
    """H3: 404/405 on /UserItems/{iid}/UserData?userId={uid} falls back to /Users/{uid}/Items/{iid}/UserData."""
    _configure_shared_receiver(monkeypatch)
    calls: list[tuple[str, str, dict]] = []

    def fake_urlopen(req, timeout=5):
        body = json.loads((req.data or b"{}").decode("utf-8"))
        calls.append((req.get_method(), req.full_url, body))
        if "/UserItems/ep-9/UserData?" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, fallback_status, "Not Supported", {}, None)
        return _FakeHttpResponse({})

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)

    res = jellyfin_receiver.send_user_item_userdata_once(
        ALICE_UID,
        "ep-9",
        position_ticks=420_000_000,
    )
    assert res == {"ok": True}
    assert len(calls) == 2
    assert calls[0][0] == "POST"
    assert f"/UserItems/ep-9/UserData?userId={ALICE_UID}" in calls[0][1]
    assert calls[0][2] == {"PlaybackPositionTicks": 420_000_000}
    assert calls[1][0] == "POST"
    assert calls[1][1].endswith(f"/Users/{ALICE_UID}/Items/ep-9/UserData")
    assert calls[1][2] == {"PlaybackPositionTicks": 420_000_000}
    assert jellyfin_receiver.status()["last_user_watch_sync_ok"] is True


def test_non_completed_stop_updates_userdata_and_played_percentage_marks_played(
    monkeypatch, tmp_path
) -> None:
    """H3: Partial stop writes resume ticks via UserData; threshold completion writes PlayedItems + 0 ticks."""
    _isolate_state_dir(monkeypatch, tmp_path)
    _configure_shared_receiver(monkeypatch)
    calls: list[tuple[str, str, bytes]] = []

    def fake_urlopen(req, timeout=5):
        calls.append((req.get_method(), req.full_url, bytes(req.data or b"")))
        return _FakeHttpResponse({})

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)

    now_item = {
        "url": "http://127.0.0.1:8096/Videos/ep-5/stream?static=true",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-5",
        "jellyfin_play_session_id": "ps-5",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    # Partial stop with pos_ticks > 0 -> UserData only (no PlayedItems).
    partial = jellyfin_service.sync_user_watch_stopped(
        now_item,
        {
            "ItemId": "ep-5",
            "PlaySessionId": "ps-5",
            "PositionTicks": 600_000_000,
            "RunTimeTicks": 12_000_000_000,
        },
    )
    assert partial == {"ok": True, "marked_played": False}
    assert len(calls) == 1
    assert f"/UserItems/ep-5/UserData?userId={ALICE_UID}" in calls[0][1]
    assert json.loads(calls[0][2].decode("utf-8")) == {"PlaybackPositionTicks": 600_000_000}

    # Zero-tick stop -> skipped (does not clobber existing resume position).
    calls.clear()
    zero = jellyfin_service.sync_user_watch_stopped(
        now_item,
        {"ItemId": "ep-5", "PlaySessionId": "ps-5", "PositionTicks": 0, "RunTimeTicks": 12_000_000_000},
    )
    assert zero == {"ok": True, "marked_played": False, "skipped": True}
    assert calls == []

    # PlayedPercentage meeting completion threshold (even without RunTimeTicks) marks played + zeros ticks.
    calls.clear()
    pct_done = jellyfin_service.sync_user_watch_stopped(
        now_item,
        {"ItemId": "ep-5", "PlaySessionId": "ps-5", "PositionTicks": 11_900_000_000, "PlayedPercentage": 99.1},
    )
    assert pct_done == {"ok": True, "marked_played": True}
    assert any(u.endswith(f"/Users/{ALICE_UID}/PlayedItems/ep-5") for _, u, _ in calls)
    assert any(
        "/UserItems/ep-5/UserData?" in u
        and json.loads(body.decode("utf-8")) == {"PlaybackPositionTicks": 0, "Played": True}
        for _, u, body in calls
    )


def test_episode_switch_during_inflight_progress_post_does_not_write_stale_userdata_or_reset_throttle(
    monkeypatch, tmp_path
) -> None:
    """M1 race: episode 1 completes and episode 2 starts while /Sessions/Playing/Progress is in flight."""
    _isolate_state_dir(monkeypatch, tmp_path)
    _configure_shared_receiver(monkeypatch)

    ep1_now = {
        "url": "http://127.0.0.1:8096/Videos/ep-1/stream?static=true",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-1",
        "jellyfin_media_source_id": "ms-1",
        "jellyfin_play_session_id": "ps-1",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    ep2_now = {
        "url": "http://127.0.0.1:8096/Videos/ep-2/stream?static=true",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-2",
        "jellyfin_media_source_id": "ms-2",
        "jellyfin_play_session_id": "ps-2",
        "jellyfin_controlling_user_id": BOB_UID,
    }

    state.NOW_PLAYING = dict(ep1_now)
    state.SESSION_STATE = "playing"
    mono = [2000.0]
    monkeypatch.setattr(jellyfin_service.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda keys: {"pause": False, "time-pos": 180.0, "duration": 1200.0},
    )

    entered_progress = threading.Event()
    release_progress = threading.Event()
    recorded: list[tuple[str, str, bytes]] = []
    recorded_lock = threading.Lock()

    def fake_urlopen(req, timeout=5):
        body = bytes(req.data or b"")
        with recorded_lock:
            recorded.append((req.get_method(), req.full_url, body))
        if "/Sessions/Playing/Progress" in req.full_url:
            entered_progress.set()
            assert release_progress.wait(5.0), "progress POST was never released"
        return _FakeHttpResponse({})

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)

    progress_thread = threading.Thread(target=jellyfin_receiver.send_progress_once, daemon=True)
    progress_thread.start()
    assert entered_progress.wait(2.0), "send_progress_once never entered HTTP POST"

    # While /Sessions/Playing/Progress for ep-1 is in flight:
    # 1) ep-1 completes and syncs PlayedItems + PlaybackPositionTicks=0.
    stop_res = jellyfin_service.sync_user_watch_stopped(
        ep1_now,
        {
            "ItemId": "ep-1",
            "PlaySessionId": "ps-1",
            "PositionTicks": 12_000_000_000,
            "RunTimeTicks": 12_000_000_000,
        },
    )
    assert stop_res == {"ok": True, "marked_played": True}

    # 2) Playback moves on to ep-2 (Bob) and initializes ep-2's throttle window at t=2000s.
    state.NOW_PLAYING = dict(ep2_now)
    jellyfin_service.sync_user_watch_start(
        ep2_now,
        {"ItemId": "ep-2", "PlaySessionId": "ps-2", "IsPaused": False, "PositionTicks": 0},
    )
    with recorded_lock:
        recorded.clear()

    # Release the stale ep-1 /Sessions/Playing/Progress response and let its hook run.
    release_progress.set()
    progress_thread.join(timeout=5.0)
    assert not progress_thread.is_alive()

    # Stale ep-1 progress MUST NOT write UserData for ep-1 (for Alice OR Bob).
    with recorded_lock:
        after_switch_calls = list(recorded)
    assert after_switch_calls == [], f"stale progress wrote unexpectedly: {after_switch_calls}"

    # ep-2's throttle state must remain intact (a +5s tick for ep-2 is still throttled).
    mono[0] = 2005.0
    ep2_5s = jellyfin_service.sync_user_watch_progress(
        ep2_now,
        {"ItemId": "ep-2", "PlaySessionId": "ps-2", "IsPaused": False, "PositionTicks": 50_000_000},
    )
    assert ep2_5s == {"ok": True, "throttled": True}


def test_stop_during_inflight_progress_post_skips_stale_userdata(monkeypatch, tmp_path) -> None:
    """M1 race (stop-to-idle): stopping ep-1 while progress POST is in flight blocks stale UserData write."""
    _isolate_state_dir(monkeypatch, tmp_path)
    _configure_shared_receiver(monkeypatch)

    ep1_now = {
        "url": "http://127.0.0.1:8096/Videos/ep-1/stream?static=true",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-1",
        "jellyfin_play_session_id": "ps-1",
        "jellyfin_controlling_user_id": ALICE_UID,
    }
    state.NOW_PLAYING = dict(ep1_now)
    state.SESSION_STATE = "playing"
    playing_flag = [True]
    monkeypatch.setattr(player, "is_playing", lambda: playing_flag[0])
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda keys: {"pause": False, "time-pos": 240.0, "duration": 1200.0},
    )

    entered_progress = threading.Event()
    release_progress = threading.Event()
    userdata_calls: list[tuple[str, bytes]] = []

    def fake_urlopen(req, timeout=5):
        if "/Sessions/Playing/Progress" in req.full_url:
            entered_progress.set()
            assert release_progress.wait(5.0)
        elif "/UserData" in req.full_url:
            userdata_calls.append((req.full_url, bytes(req.data or b"")))
        return _FakeHttpResponse({})

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)

    progress_thread = threading.Thread(target=jellyfin_receiver.send_progress_once, daemon=True)
    progress_thread.start()
    assert entered_progress.wait(2.0)

    # Stop playback while progress POST is still in flight.
    jellyfin_service.sync_user_watch_stopped(
        ep1_now,
        {"ItemId": "ep-1", "PlaySessionId": "ps-1", "PositionTicks": 12_000_000_000, "RunTimeTicks": 12_000_000_000},
    )
    state.SESSION_STATE = "closed"
    playing_flag[0] = False
    userdata_calls.clear()

    release_progress.set()
    progress_thread.join(timeout=5.0)
    assert not progress_thread.is_alive()
    assert userdata_calls == []


def test_duplicate_command_short_circuits_before_user_check_and_seerr_caller_checks_active_user(
    monkeypatch, tmp_path
) -> None:
    """M2: is_duplicate_command runs before _authorize_command_user_id, and seerr_caller verifies active user."""
    _isolate_state_dir(monkeypatch, tmp_path)
    _configure_shared_receiver(monkeypatch)

    verify_calls: list[str] = []

    def fake_verify(uid: str) -> bool:
        verify_calls.append(uid)
        return uid == ALICE_UID

    monkeypatch.setattr(jellyfin_receiver, "verify_server_user_active", fake_verify)
    monkeypatch.setattr(jellyfin_receiver, "mark_command", lambda action: None)
    monkeypatch.setattr(jellyfin_receiver, "mark_heartbeat", lambda: None)

    controls = {"pause": lambda: {"ok": True}}
    req = JellyfinCommandReq(
        action="Pause",
        payload={"CommandId": "cmd-dup-1", "ControllingUserId": ALICE_UID},
    )

    first = jellyfin_service.handle_command(
        req, controls=controls, ui=_noop_ui(), command_source="server_ws"
    )
    assert first["ok"] is True
    assert verify_calls == [ALICE_UID]

    # Duplicate command_id must return immediately without re-running _authorize_command_user_id.
    dup = jellyfin_service.handle_command(
        req, controls=controls, ui=_noop_ui(), command_source="server_ws"
    )
    assert dup["suppressed_duplicate_command"] is True
    assert verify_calls == [ALICE_UID]

    # seerr_caller verifies active user just like server_ws (active passes, disabled/unknown fails closed).
    verify_calls.clear()
    assert (
        jellyfin_service._authorize_command_user_id(
            ALICE_UID, command_source="seerr_caller", server_status=jellyfin_receiver.status()
        )
        == ALICE_UID
    )
    assert (
        jellyfin_service._authorize_command_user_id(
            BOB_UID, command_source="seerr_caller", server_status=jellyfin_receiver.status()
        )
        == ""
    )
    assert verify_calls == [ALICE_UID, BOB_UID]


def test_normalize_jellyfin_cast_watch_attribution_defaults_unset_and_fails_closed_on_unknown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """M3: unset/empty defaults to initiating_user; explicit off spellings & unrecognized values fail closed."""
    assert normalize_jellyfin_cast_watch_attribution(None) == "initiating_user"
    assert normalize_jellyfin_cast_watch_attribution("") == "initiating_user"
    assert normalize_jellyfin_cast_watch_attribution("   ") == "initiating_user"
    assert normalize_jellyfin_cast_watch_attribution("initiating_user") == "initiating_user"
    assert normalize_jellyfin_cast_watch_attribution("INITIATING_USER") == "initiating_user"

    for off_val in ("off", "0", "false", "no", "none", "disable", "disabled", "NONE"):
        assert normalize_jellyfin_cast_watch_attribution(off_val) == "off"

    with caplog.at_level("WARNING"):
        assert normalize_jellyfin_cast_watch_attribution("offf") == "off"
        assert normalize_jellyfin_cast_watch_attribution("invalid_mode") == "off"
    assert any("jellyfin_cast_watch_attribution_unrecognized" in rec.message for rec in caplog.records)
