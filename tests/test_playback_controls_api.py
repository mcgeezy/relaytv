# SPDX-License-Identifier: GPL-3.0-only
"""Qt shell HTTP capability, privacy and generation contracts."""

from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
import json
import threading
from unittest.mock import Mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from relaytv_app import (
    api_auth,
    playback_service as service,
    playback_tracks,
    player,
    state,
    thumb_cache,
)
from relaytv_app.config import runtime_config
from relaytv_app.integrations import jellyfin_receiver, jellyfin_service
from relaytv_app.routes import playback_controls

GET = "/x11/overlay/playback_controls"
POST = "/x11/overlay/playback_control"
HEADER = api_auth.CONTROL_TOKEN_HEADER
PRIVATE = "http://private/video?api_key=secret"


@pytest.fixture(autouse=True)
def sample(monkeypatch):
    monkeypatch.setattr(service, "_pending_next", None)
    monkeypatch.delenv("RELAYTV_API_TOKEN", raising=False)
    runtime_config.refresh_from_env()
    monkeypatch.setattr(api_auth, "_CONTROL_TOKENS", {})
    monkeypatch.setattr(api_auth, "_DISMISS_TOKENS", {})
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "SESSION_CONTROL_REVISION", 1)
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": PRIVATE, "stream": "/private/file.mp4"})
    monkeypatch.setattr(state, "QUEUE", [])
    monkeypatch.setattr(player, "_PLAYBACK_INTENT", 42)
    monkeypatch.setattr(player, "queue_preload_pending", lambda: False)
    runtime = {
        "available": True,
        "alive": True,
        "mpv_runtime_path": PRIVATE,
        "mpv_runtime_track_list": [{"type": "video", "id": 1, "selected": True}],
        "mpv_runtime_time_pos": 12,
        "mpv_runtime_duration": 60,
        "mpv_runtime_playlist_pos": 0,
        "mpv_runtime_playlist_count": 2,
        "mpv_runtime_paused": False,
        "last_control_error": "/private/control",
    }
    monkeypatch.setattr(player, "qt_shell_runtime_telemetry", lambda: dict(runtime))
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda: dict(runtime))
    return runtime


@pytest.fixture
def client(route_app):
    return TestClient(route_app, headers={HEADER: api_auth.issue_control_token("qt_shell")})


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("method,path", [("GET", GET), ("POST", POST)])
def test_auth_matrix(route_app, monkeypatch, method, path, configured):
    if configured:
        monkeypatch.setenv("RELAYTV_API_TOKEN", "operator")
        runtime_config.refresh_from_env()
    local = TestClient(route_app, client=("127.0.0.1", 1234))
    remote = TestClient(route_app, client=("192.168.0.5", 1234))
    monkeypatch.setattr(service, "seek_relative", Mock(return_value={"error": "success"}))
    body = {"action": "seek", "sec": 1, "playback_generation": service.playback_generation()}

    def status(client, headers):
        return client.request(
            method, path, headers=headers, json=body if method == "POST" else None
        ).status_code

    dismiss = api_auth.issue_dismiss_token("qt_shell")
    token = api_auth.issue_control_token("qt_shell")
    for headers in (
        {},
        {HEADER: "wrong"},
        {"Authorization": "Bearer wrong"},
        {api_auth.OVERLAY_TOKEN_HEADER: api_auth.overlay_client_token()},
        {api_auth.DISMISS_TOKEN_HEADER: dismiss},
        {HEADER: dismiss},
        {HEADER: api_auth.overlay_client_token()},
    ):
        assert status(local, headers) == status(remote, headers) == 401
    assert status(local, {HEADER: token}) == 200
    assert status(remote, {HEADER: token}) == 401
    bearer = {"Authorization": "Bearer operator"}
    assert status(remote, bearer) == status(local, bearer) == (200 if configured else 401)
    if method == "POST":
        for headers in ({}, {HEADER: token}, bearer):
            assert status(local, {**headers, "Sec-Fetch-Site": "cross-site"}) == 403
            assert status(remote, {**headers, "Origin": "https://other.example"}) == 403
        # Middleware must run before body parsing, even with operator auth disabled.
        assert (
            remote.post(
                path, content=b"{", headers={"Content-Type": "application/json"}
            ).status_code
            == 401
        )
    api_auth.revoke_control_token("qt_shell")
    assert status(local, {HEADER: token}) == 401


def test_controls_middleware_rejects_before_route(route_app):
    route_app.dependency_overrides[playback_controls._require_controls] = lambda: None
    client = TestClient(route_app)
    for response in (client.get(GET), client.post(POST, json={})):
        assert response.status_code == 401
        assert "no-store" in response.headers["Cache-Control"]


def test_controls_router_alone_requires_credentials():
    app = FastAPI()
    app.include_router(playback_controls.router)
    client = TestClient(app, client=("::1", 1234))
    for response in (
        client.get(GET),
        client.post(POST, json={"action": "next", "playback_generation": "old"}),
    ):
        assert response.status_code == 401
        assert "no-store" in response.headers["Cache-Control"]
    assert (
        client.get(GET, headers={HEADER: api_auth.issue_control_token("qt_shell")}).status_code
        == 200
    )


def test_control_token_scope_and_rotation(route_app, monkeypatch):
    monkeypatch.setenv("RELAYTV_API_TOKEN", "operator")
    runtime_config.refresh_from_env()
    old = api_auth.issue_control_token("qt_shell")
    other = api_auth.issue_control_token("other")
    token = api_auth.issue_control_token("qt_shell")
    assert token != old and api_auth.current_control_token("qt_shell") == token
    allowed = api_auth.control_request_allowed
    assert not allowed("GET", GET, control_token=old, client_host="localhost")
    assert not allowed("GET", GET, control_token=token, client_host="testclient")
    for host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"):
        assert allowed("GET", GET, control_token=token, client_host=host)
        assert allowed("POST", POST, control_token=token, client_host=host)
        assert not allowed("POST", GET, control_token=token, client_host=host)
        assert not allowed("GET", POST, control_token=token, client_host=host)
    for path in ("/close", "/x11/overlay/client_state", "/x11/overlay/dismiss"):
        assert TestClient(route_app).post(path, headers={HEADER: token}).status_code == 401
    api_auth.revoke_control_token("qt_shell")
    assert allowed("GET", GET, control_token=other, client_host="localhost")


@pytest.mark.parametrize(
    "body",
    [
        {"action": "seek_abs"},
        {"action": "seek_abs", "sec": -1},
        {"action": "seek"},
        {"action": "seek", "sec": "10"},
        {"action": "seek", "sec": True},
        {"action": "seek", "sec": 3601},
        {"action": "seek", "sec": -3601},
        {"action": "seek", "sec": float("nan")},
        {"action": "seek_abs", "sec": float("inf")},
        {"action": "seek", "sec": -float("inf")},
        {"action": "seek", "sec": 0, "off": True},
        {"action": "seek_abs", "sec": 1, "track_id": 1},
        {"action": "live", "sec": 0},
        {"action": "live", "off": True},
        {"action": "next", "paused": False},
        {"action": "next", "track_id": 0},
        {"action": "toggle_pause", "sec": 0},
        {"action": "toggle_pause", "paused": 1},
        {"action": "toggle_pause", "track_id": 2},
        {"action": "select_audio"},
        {"action": "select_audio", "track_id": False},
        {"action": "select_audio", "track_id": 1, "off": True},
        {"action": "select_subtitle"},
        {"action": "select_subtitle", "track_id": None},
        {"action": "select_subtitle", "off": True, "track_id": 0},
        {"action": "select_subtitle", "track_id": True},
        {"action": "select_subtitle", "track_id": -1},
        {"action": "select_subtitle", "track_id": "0"},
        {"action": "select_subtitle", "off": 1},
        {"action": "select_subtitle", "track_id": 2, "sec": 0},
        {"action": "next", "playback_generation": ""},
        {"action": "next", "playback_generation": "  "},
        {"action": "next", "playback_generation": None},
        {"action": "next", "url": PRIVATE},
        {"action": "stop"},
        {},
    ],
)
def test_invalid_action(client, body):
    raw = json.dumps({"playback_generation": "stale", **body})
    response = client.post(POST, content=raw, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid playback control request"}


def test_missing_generation(client):
    assert client.post(POST, json={"action": "next"}).status_code == 422


@pytest.mark.parametrize(
    "body,module,method,args,kwargs",
    [
        ({"action": "toggle_pause"}, service, "set_paused", (None,), {}),
        ({"action": "toggle_pause", "paused": False}, service, "set_paused", (False,), {}),
        ({"action": "seek", "sec": -10}, service, "seek_relative", (-10,), {}),
        ({"action": "seek_abs", "sec": 0}, service, "seek_absolute", (0,), {}),
        ({"action": "live"}, service, "seek_to_live", (), {}),
        (
            {"action": "next"},
            service,
            "advance_queue",
            (),
            {"mode": "next", "prefer_playlist_next": True},
        ),
        (
            {"action": "select_audio", "track_id": 0},
            playback_tracks,
            "select_audio_track",
            (0,),
            {"persist_preference": False},
        ),
        (
            {"action": "select_subtitle", "track_id": 2},
            playback_tracks,
            "select_subtitle_track",
            (2,),
            {"off": False, "persist_preference": False},
        ),
        (
            {"action": "select_subtitle", "off": True},
            playback_tracks,
            "select_subtitle_track",
            (None,),
            {"off": True, "persist_preference": False},
        ),
    ],
)
def test_dispatch_and_stale_generation(client, monkeypatch, body, module, method, args, kwargs):
    generation = client.get(GET).json()["playback_generation"]
    expected = {"ok": True, "action": body["action"], "playback_generation": generation}
    result = {
        "error": "success",
        "request_id": PRIVATE,
        "now_playing": state.NOW_PLAYING,
        "ack_reason": PRIVATE,
    }
    if method == "set_paused":
        result.update(ack_observed=False, ack_reason="control_pending")
        target = body.get("paused", True)
        expected.update(paused=target, ack_observed=False, ack_reason="control_pending")
        result = (result, target)
    if method == "seek_absolute":
        result.update(position=0, ack_observed=True, ack_reason="playback_restarted")
        expected.update(position=0, ack_observed=True, ack_reason="playback_restarted")
    command = Mock(return_value=result)
    monkeypatch.setattr(module, method, command)
    request = {"playback_generation": generation, **body}
    response = client.post(POST, json=request)
    assert response.status_code == 200 and response.json() == expected
    player.claim_playback_intent()
    response = client.post(POST, json=request)
    assert response.status_code == 409 and response.json()["detail"] == "superseded"
    command.assert_called_once_with(*args, expected_generation=generation, **kwargs)


@pytest.mark.parametrize("during", ["read", "write"])
def test_pause_rechecks_generation_after_blocking_ipc(client, monkeypatch, during):
    entered, release = threading.Event(), threading.Event()

    def block(*args):
        entered.set()
        assert release.wait(5)
        return False if during == "read" else {"error": "success"}

    write = Mock(
        return_value={"error": "success"}, side_effect=block if during == "write" else None
    )
    monkeypatch.setattr(player, "mpv_get", block if during == "read" else lambda prop: False)
    monkeypatch.setattr(player, "mpv_set_result", write)
    record = Mock()
    monkeypatch.setattr(service, "_record_paused", record)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", Mock())
    request = {"action": "toggle_pause", "playback_generation": service.playback_generation()}
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(client.post, POST, json=request)
        try:
            assert entered.wait(5)
            player.claim_playback_intent()
        finally:
            release.set()
        response = pending.result(5)
    assert response.status_code == 409 and response.json()["detail"] == "superseded"
    record.assert_not_called()
    assert write.call_count == (1 if during == "write" else 0)


@pytest.mark.parametrize(
    "error,code",
    [
        (HTTPException(502, PRIVATE), 502),
        (RuntimeError(PRIVATE), 500),
        (service.QueueAdvanceEmptyError(PRIVATE), 409),
        (HTTPException(409, "superseded"), 409),
    ],
)
def test_command_errors_are_private(client, monkeypatch, error, code):
    monkeypatch.setattr(service, "advance_queue", Mock(side_effect=error))
    response = client.post(
        POST, json={"action": "next", "playback_generation": service.playback_generation()}
    )
    assert response.status_code == code and PRIVATE not in response.text
    if getattr(error, "detail", "") == "superseded":
        assert response.json()["detail"] == "superseded"


def test_cached_snapshot_and_explicit_discovery(client, sample, monkeypatch):
    state.NOW_PLAYING.update(
        provider="jellyfin",
        jellyfin_item_id="secret",
        thumbnail=PRIVATE,
        audio_streams=[{"index": 0, "language": "eng", "display": PRIVATE, "url": PRIVATE}],
    )
    sample["mpv_runtime_track_list"].append({"type": "sub", "id": 1, "title": "/private/title"})
    blocked = Mock(side_effect=AssertionError("unexpected I/O"))
    for module, name in (
        (jellyfin_receiver, "get_item_detail"),
        (jellyfin_receiver, "_open_http"),
        (jellyfin_service, "track_detail"),
        (thumb_cache, "attach_local_thumbnail"),
        (thumb_cache._Q, "put_nowait"),
        (player, "mpv_get_many"),
        (import_module("relaytv_app.routes.status"), "_status_payload"),
    ):
        monkeypatch.setattr(module, name, blocked)

    def discover(now, **kwargs):
        assert now["jellyfin_item_id"] == "secret"
        state.NOW_PLAYING.update(subtitle_streams=[{"index": 1, "title": "/private/file.srt"}])
        return {"private": PRIVATE}

    lookup = Mock(side_effect=discover)
    monkeypatch.setattr(playback_tracks, "discover_tracks_coalesced", lookup)
    response = client.get(GET)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert response.headers["Pragma"] == "no-cache" and response.headers["Expires"] == "0"
    assert "private" not in response.text and "secret" not in response.text
    body = response.json()
    assert set(body) == set(
        "ok playback_generation state playing paused has_video position duration clock_offset "
        "clock_projected seekable live can_skip_relative dvr queue_length has_next audio_tracks "
        "subtitle_tracks audio_count subtitle_count subtitle_state needs_discovery".split()
    )
    assert body["ok"] and body["playing"] and body["has_video"] and not body["paused"]
    assert body["has_next"] and body["queue_length"] == 0
    assert body["audio_count"] == 1 and body["audio_tracks"][0]["id"] == 0
    assert body["needs_discovery"] and body["subtitle_count"] == 0
    lookup.assert_not_called()
    for _ in range(2):
        response = client.get(GET + "?discover_tracks=1")
        assert "private" not in response.text and "secret" not in response.text
        body = response.json()
        assert not body["needs_discovery"] and body["subtitle_count"] == 1
        assert body["subtitle_tracks"][0]["is_off"]
    lookup.assert_called_once()
    blocked.assert_not_called()


def test_clock_queue_and_video_flags(client, sample):
    state.NOW_PLAYING.update(
        provider="plex",
        plex_item_id="private",
        plex_stream_mode="transcode",
        _playback_started_pos=2700,
        duration_sec=5400,
    )
    sample.update(mpv_runtime_playlist_count=1, mpv_runtime_paused=True)
    sample["mpv_runtime_track_list"][0]["albumart"] = True
    sample["mpv_runtime_track_list"].append({"type": "video", "selected": False})
    body = client.get(GET).json()
    assert body["clock_projected"] and body["clock_offset"] == 2700
    assert body["position"] == 2712 and body["duration"] == 5400
    assert not body["has_next"] and not body["has_video"] and body["paused"]
    assert body["state"] == "paused" and body["playing"]
    state.QUEUE.append({"url": PRIVATE})
    state.NOW_PLAYING = {"provider": "iptv", "url": PRIVATE}
    sample["mpv_runtime_demuxer_cache_state"] = {
        "seekable-ranges": [{"start": 10, "end": 110}],
        "file": PRIVATE,
    }
    response = client.get(GET)
    assert PRIVATE not in response.text
    body = response.json()
    assert body["queue_length"] == 1 and body["has_next"]
    assert body["live"] and body["seekable"] and body["dvr"]["delay_sec"] == 98


def test_pause_pending_preserves_generation_without_retry(client, monkeypatch):
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "SESSION_PAUSE_REVISION", 1)
    monkeypatch.setattr(state, "_persist_session_payload", Mock(return_value=True))
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", Mock())
    write = Mock(
        return_value={"error": "success", "ack_observed": False, "ack_reason": "control_pending"}
    )
    monkeypatch.setattr(player, "mpv_set_result", write)
    initial = client.get(GET).json()["playback_generation"]
    request = {"action": "toggle_pause", "paused": True, "playback_generation": initial}
    response = client.post(POST, json=request)
    generation = client.get(GET).json()["playback_generation"]
    assert generation == initial and state.SESSION_STATE == "paused"
    assert response.json() == {
        "ok": True,
        "action": "toggle_pause",
        "paused": True,
        "playback_generation": generation,
        "ack_observed": False,
        "ack_reason": "control_pending",
    }
    write.assert_called_once_with("pause", True)


@pytest.mark.parametrize("change", ["intent", "playlist"])
def test_replacement_during_snapshot_cannot_relabel_old_tracks(client, sample, monkeypatch, change):
    entered, release = threading.Event(), threading.Event()

    def read_sample():
        outgoing = dict(sample)
        entered.set()
        assert release.wait(5)
        return outgoing

    monkeypatch.setattr(player, "qt_shell_runtime_telemetry", read_sample)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(client.get, GET)
        try:
            assert entered.wait(5)
            if change == "intent":
                player.claim_playback_intent()
            else:
                sample.update(mpv_runtime_playlist_pos=1, mpv_runtime_time_pos=0, mpv_runtime_track_list=[])
        finally:
            release.set()
        response = pending.result(5)
    assert response.status_code == 409 and response.json()["detail"] == "superseded"


def test_stale_display_telemetry_does_not_invalidate_command(client, sample, monkeypatch):
    sample["mpv_runtime_playlist_pos"] = 4
    monkeypatch.setattr(player, "qt_shell_runtime_telemetry", lambda: {"available": False})
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"time-pos": 10})
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(player, "_mark_playback_transition", Mock())
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    write = Mock(return_value={"error": "success"})
    monkeypatch.setattr(player, "mpv_command", write)
    body = dict(
        action="seek_abs", sec=15, playback_generation=client.get(GET).json()["playback_generation"]
    )
    assert client.post(POST, json=body).status_code == 200
    sample["mpv_runtime_playlist_pos"] += 1
    assert client.post(POST, json=body).status_code == 409
    write.assert_called_once_with(["seek", 15, "absolute"])


@pytest.mark.parametrize("provider", ["rtsp", "iptv", "generic", "plex"])
def test_fenced_seek_matrix(client, monkeypatch, provider):
    state.NOW_PLAYING.update(provider=provider, plex_stream_mode="transcode")
    props = {
        "seekable": False,
        "time-pos": 20,
        "demuxer-cache-state": {"seekable-ranges": [{"start": 10, "end": 110}]},
    }
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: props)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "_mark_playback_transition", Mock())
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    write = Mock(return_value={"error": "success"})
    monkeypatch.setattr(player, "mpv_command", write)
    generation = client.get(GET).json()["playback_generation"]
    for action in ({"action": "seek_abs", "sec": 108}, {"action": "live"}):
        response = client.post(POST, json=dict(action, playback_generation=generation))
        assert response.status_code == (200 if provider == "iptv" else 409)
    assert [c.args[0] for c in write.call_args_list] == (
        [["seek", 109.5, "absolute+exact"]] * 2 if provider == "iptv" else []
    )


def test_accepted_unconfirmed_next_reports_pending(client, monkeypatch):
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda *a, **kw: {
            "playlist-count": 2,
            "playlist-pos": 0,
            "path": PRIVATE,
        },
    )
    monkeypatch.setattr(player, "_mpv_cache_clear_media_state", Mock())
    command = Mock(return_value={"error": "success"})
    monkeypatch.setattr(player, "mpv_command", command)
    monkeypatch.setattr(service, "_confirm_playlist_advance", lambda *a: None)
    token = client.get(GET).json()["playback_generation"]
    response = client.post(POST, json={"action": "next", "playback_generation": token})
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "action": "next",
        "playback_generation": token,
        "ack_reason": "control_pending",
        "ack_observed": False,
    }
    command.assert_called_once_with(["playlist-next", "weak"])


@pytest.mark.parametrize("provider", ["generic", "iptv"])
def test_independent_paths_stay_private_across_advances(client, sample, monkeypatch, tmp_path, provider):
    paths = ["start", "https://host/live/alice/password/42.ts", "/home/alice/password.ts",
             "file:///mnt/alice/password.mkv"]
    monkeypatch.setattr(state, "HISTORY", [])
    monkeypatch.setattr(state, "NOW_PLAYING", {"provider": provider, "url": "start"})
    monkeypatch.setattr(state, "SESSION_POSITION", 0)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    for name in ("history", "session"):
        publisher = state._Publisher(name, lambda name=name: str(tmp_path / name))
        monkeypatch.setattr(state, f"_{name.upper()}_PUBLISHER", publisher)
    sample.update(mpv_runtime_playlist_count=len(paths), mpv_runtime_path=paths[0])

    def read(*args, **kwargs):
        pos = sample["mpv_runtime_playlist_pos"]
        return {"playlist-pos": pos, "playlist-count": len(paths), "path": paths[pos]}

    def advance(cmd):
        assert cmd == ["playlist-next", "weak"]
        sample["mpv_runtime_playlist_pos"] += 1
        sample["mpv_runtime_path"] = paths[sample["mpv_runtime_playlist_pos"]]
        return {"error": "success"}

    monkeypatch.setattr(player, "mpv_get_many", read)
    monkeypatch.setattr(player, "mpv_command", advance)
    monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", False)
    monkeypatch.setattr(player, "_LAST_MPV_SUB_HIDDEN", False)
    references = set()
    for pos, path in enumerate(paths[1:], 1):
        token = client.get(GET).json()["playback_generation"]
        result = client.post(POST, json={"action": "next", "playback_generation": token})
        assert result.status_code == 200
        queue, history = client.get("/queue"), client.get("/history")
        assert queue.status_code == history.status_code == 200
        disk = (tmp_path / "history").read_text()
        for output in (queue.text, history.text, disk, (tmp_path / "session").read_text()):
            assert "alice" not in output and "password" not in output
        now = state.NOW_PLAYING
        assert player._telemetry_matches_active_playback_path(path, now, require_match=True)
        ref = now["url"]
        assert ref.startswith("playlist://item/") and ref == now["stream"] == now["input"]
        assert json.loads(disk)["history"][0]["url"] == ref
        for row in (queue.json()["now_playing"], history.json()["history"][0]):
            if provider == "iptv":
                assert "url" not in row and "input" not in row
            else:
                assert row["url"] == ref
        references.add(ref)
        assert len(references) == pos
        if provider == "iptv":
            assert now["provider"] == history.json()["history"][0]["provider"] == "iptv"
            assert client.get(GET).json()["live"]


@pytest.mark.parametrize("action", [
    {"action": "toggle_pause", "paused": True}, {"action": "seek_abs", "sec": 9},
    {"action": "select_audio", "track_id": 1}, {"action": "select_subtitle", "off": True},
    {"action": "next"}, {"action": "next", "preload": True},
])
@pytest.mark.parametrize("replacement", ["load", "auto"])
def test_engine_dispatch_rejects_delayed_command(client, sample, monkeypatch, action, replacement):
    from relaytv_app.qt_shell_engine import QtRuntimeController

    engine = Mock()
    engine._get_property_string.return_value = "0"
    controller = QtRuntimeController(control_file="", engine=engine)
    sample["playback_instance"] = controller.control_state["playback_instance"]
    action = dict(action)
    fallback = Mock()
    if action.pop("preload", False):
        sample["control_file"] = "test"
        state.QUEUE.append({"url": "queued"})
        monkeypatch.setattr(player, "_is_playing", lambda: True)
        monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda **kw: dict(sample))
        monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", "")
        monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", "")
        monkeypatch.setattr(player, "_MPV_UPNEXT_PENDING", False)
        monkeypatch.setattr(player, "_mpv_up_next_load_target",
                            lambda item: (["loadfile", "queued", "append"], "queued"))
        monkeypatch.setattr(player, "play_item", fallback)
        monkeypatch.setattr(state, "persist_queue_payload", Mock())
    entered, release = threading.Event(), threading.Event()

    def send(path, payload, **kwargs):
        if payload["action"] != "load_stream":
            entered.set()
            assert release.wait(5)
        return controller.handle_control_request(payload)

    monkeypatch.setattr(player.qt_control_ipc, "send_control_command_socket", send)
    monkeypatch.setattr(player, "_qt_shell_runtime_resolve_control_file", lambda: "test")
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: True)
    monkeypatch.setattr(player, "_mark_playback_transition", Mock())
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {
        "time-pos": 1, "duration": 30, "playlist-count": 2, "playlist-pos": 0,
        "track-list": [{"id": 1, "type": "audio"}],
    })
    token = client.get(GET).json()["playback_generation"]
    with ThreadPoolExecutor() as pool:
        future = pool.submit(client.post, POST, json=dict(action, playback_generation=token))
        try:
            assert entered.wait(3)
            # Leave the heartbeat stale. Only the live engine can detect this change.
            if replacement == "load":
                player.claim_playback_intent()
                result = pool.submit(player._qt_shell_runtime_load_stream, "B").result(2)
                assert result["error"] == "success"
                engine.load_stream.assert_called_once()
            else:
                engine._get_property_string.return_value = "1"
        finally:
            release.set()
        response = future.result(3)
    engine.set_property.assert_not_called()
    engine.command_list.assert_not_called()
    fallback.assert_not_called()
    assert response.status_code == 409


def test_controls_cache_headers_on_all_paths(client, route_app, monkeypatch):
    generation = service.playback_generation()
    body = {"action": "next", "playback_generation": generation}
    monkeypatch.setattr(service, "advance_queue", Mock(return_value={"ok": True}))
    for response, status in (
        (client.get(GET), 200), (client.post(POST, json=body), 200),
        (client.get(POST), 405), (client.post(GET), 405),
        (client.post(POST, json={}), 422),
        (client.post(POST, json={**body, "playback_generation": "stale"}), 409),
        (client.post(POST, headers={"Sec-Fetch-Site": "cross-site"}), 403),
        (TestClient(route_app).get(GET), 401), (TestClient(route_app).post(POST), 401),
    ):
        assert response.status_code == status
        assert response.headers["Cache-Control"] == "no-store, no-cache, must-revalidate, max-age=0"
        assert response.headers["Pragma"] == "no-cache"


def test_legacy_next_preserves_empty_queue_error(client, monkeypatch):
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    command = Mock()
    monkeypatch.setattr(player, "mpv_command", command)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"playlist-pos": 0, "playlist-count": 2})
    response = client.post("/next")
    assert response.status_code == 400 and response.json()["detail"] == "Queue is empty"
    command.assert_not_called()
