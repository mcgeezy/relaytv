# SPDX-License-Identifier: GPL-3.0-only
import pytest

from relaytv_app.integrations import seerr_sessions
from relaytv_app.integrations.seerr_client import SeerrError, SeerrJsonResponse


class _Config:
    enabled = True
    configured = True
    configuration_error = ""
    server_url = "https://seerr.example"
    api_key = ""
    request_mode = "caller_session"


@pytest.fixture(autouse=True)
def _clear_sessions():
    seerr_sessions.retire_all()
    yield
    seerr_sessions.retire_all()


def test_quick_connect_keeps_upstream_secret_and_cookie_server_side(monkeypatch) -> None:
    calls = []

    class _Client:
        def __init__(self, config, **kwargs):
            calls.append(("init", kwargs))

        def request_json_response(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            if path.endswith("/initiate"):
                return SeerrJsonResponse(
                    data={"code": "123456", "secret": "abcdef1234567890"}, status=200
                )
            assert path.endswith("/authenticate")
            return SeerrJsonResponse(
                data={
                    "id": 7,
                    "displayName": "Alex",
                    "username": "alex",
                    "email": "private@example.com",
                    "permissions": 999,
                },
                status=200,
                set_cookies=(
                    "connect.sid=s%3Aupstream-secret.signature; Path=/; HttpOnly; SameSite=Lax",
                ),
            )

        def get(self, path, **kwargs):
            calls.append(("GET", path, kwargs))
            return {"authenticated": True}

    monkeypatch.setattr(seerr_sessions.SeerrConfig, "current", lambda: _Config())
    monkeypatch.setattr(seerr_sessions, "SeerrClient", _Client)

    started = seerr_sessions.initiate()
    assert started["code"] == "123456"
    assert "abcdef1234567890" not in str(started)

    session_id, completed = seerr_sessions.complete(started["flow_id"])

    assert session_id
    assert "upstream-secret" not in str(completed)
    assert completed["identity"] == {
        "id": 7,
        "display_name": "Alex",
        "username": "alex",
    }
    stored = seerr_sessions.resolve(session_id)
    assert stored is not None
    assert stored.cookie == "connect.sid=s%3Aupstream-secret.signature"
    assert "private@example.com" not in str(completed)
    assert calls[-1][2]["auth"] is False


def test_quick_connect_pending_flow_can_be_polled(monkeypatch) -> None:
    class _Client:
        def __init__(self, config, **kwargs):
            pass

        def request_json_response(self, method, path, **kwargs):
            return SeerrJsonResponse(
                data={"code": "654321", "secret": "abcdef1234567890"}, status=200
            )

        def get(self, path, **kwargs):
            return {"authenticated": False}

    monkeypatch.setattr(seerr_sessions.SeerrConfig, "current", lambda: _Config())
    monkeypatch.setattr(seerr_sessions, "SeerrClient", _Client)

    started = seerr_sessions.initiate()
    session_id, result = seerr_sessions.complete(started["flow_id"])

    assert session_id is None
    assert result == {"connected": False, "pending": True}


def test_quick_connect_probe_validates_upstream_without_storing_flow(monkeypatch) -> None:
    calls = []

    class _Client:
        def __init__(self, config, **kwargs):
            pass

        def request_json_response(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            return SeerrJsonResponse(
                data={"code": "123456", "secret": "abcdef1234567890"}, status=200
            )

    monkeypatch.setattr(seerr_sessions, "SeerrClient", _Client)

    seerr_sessions.probe_quick_connect(_Config())

    assert calls == [
        (
            "POST",
            "/auth/jellyfin/quickconnect/initiate",
            {"auth": False},
        )
    ]
    assert seerr_sessions._FLOWS == {}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"code": "123456"},
        {"code": "123456", "secret": "not-a-secret"},
        {"code": "x" * 33, "secret": "abcdef1234567890"},
    ],
)
def test_quick_connect_probe_rejects_invalid_challenges(monkeypatch, payload) -> None:
    class _Client:
        def __init__(self, config, **kwargs):
            pass

        def request_json_response(self, method, path, **kwargs):
            return SeerrJsonResponse(data=payload, status=200)

    monkeypatch.setattr(seerr_sessions, "SeerrClient", _Client)

    with pytest.raises(SeerrError) as exc_info:
        seerr_sessions.probe_quick_connect(_Config())

    assert exc_info.value.code == "seerr_invalid_response"
    assert seerr_sessions._FLOWS == {}


def test_session_is_retired_when_server_or_mode_changes(monkeypatch) -> None:
    now = [100.0]
    monkeypatch.setattr(seerr_sessions.time, "monotonic", lambda: now[0])
    config = _Config()
    monkeypatch.setattr(seerr_sessions.SeerrConfig, "current", lambda: config)
    session_id = "A" * 43
    seerr_sessions._SESSIONS[session_id] = seerr_sessions.CallerSession(
        cookie="connect.sid=value",
        server_url=config.server_url,
        identity={"id": 1, "display_name": "A", "username": "a"},
        expires_at=200.0,
    )

    assert seerr_sessions.resolve(session_id) is not None
    now[0] = 201.0
    assert seerr_sessions.resolve(session_id) is None

    now[0] = 100.0
    seerr_sessions._SESSIONS[session_id] = seerr_sessions.CallerSession(
        cookie="connect.sid=value",
        server_url="https://old.example",
        identity={"id": 1},
        expires_at=200.0,
    )
    assert seerr_sessions.resolve(session_id) is None


def test_quick_connect_evicts_the_oldest_flow_instead_of_locking_out(monkeypatch) -> None:
    monkeypatch.setattr(seerr_sessions.SeerrConfig, "current", lambda: _Config())
    monkeypatch.setattr(
        seerr_sessions, "_initiate_upstream", lambda _config: ("123456", "abcdef1234567890")
    )
    monkeypatch.setattr(seerr_sessions.time, "monotonic", lambda: 100.0)
    for index in range(seerr_sessions.MAX_FLOWS):
        seerr_sessions._FLOWS[f"flow-{index}"] = seerr_sessions._Flow(
            secret="abcdef1234567890",
            server_url="https://seerr.example",
            expires_at=200.0,
        )

    started = seerr_sessions.initiate()

    assert started["flow_id"] in seerr_sessions._FLOWS
    assert len(seerr_sessions._FLOWS) == seerr_sessions.MAX_FLOWS
    assert "flow-0" not in seerr_sessions._FLOWS
    assert "flow-1" in seerr_sessions._FLOWS


def test_completing_sign_in_at_capacity_evicts_the_oldest_session(monkeypatch) -> None:
    class _Client:
        def __init__(self, config, **kwargs):
            pass

        def get(self, path, **kwargs):
            return {"authenticated": True}

        def request_json_response(self, method, path, **kwargs):
            return SeerrJsonResponse(
                data={"id": 7, "displayName": "Alex", "username": "alex"},
                status=200,
                set_cookies=(
                    "connect.sid=stale; Path=/",
                    "other=kept; Path=/",
                    "connect.sid=fresh; Path=/",
                ),
            )

    monkeypatch.setattr(seerr_sessions.SeerrConfig, "current", lambda: _Config())
    monkeypatch.setattr(seerr_sessions, "SeerrClient", _Client)
    monkeypatch.setattr(seerr_sessions.time, "monotonic", lambda: 100.0)
    flow_id = "F" * 43
    seerr_sessions._FLOWS[flow_id] = seerr_sessions._Flow(
        secret="abcdef1234567890", server_url="https://seerr.example", expires_at=200.0
    )
    for index in range(seerr_sessions.MAX_SESSIONS):
        seerr_sessions._SESSIONS[f"session-{index}"] = seerr_sessions.CallerSession(
            cookie="connect.sid=x",
            server_url="https://seerr.example",
            identity={"id": 1},
            expires_at=200.0,
        )

    session_id, result = seerr_sessions.complete(flow_id)

    assert result["connected"] is True
    assert len(seerr_sessions._SESSIONS) == seerr_sessions.MAX_SESSIONS
    assert "session-0" not in seerr_sessions._SESSIONS
    # A cookie the server cleared and reset in one response is sent once, as
    # its final value.
    assert seerr_sessions._SESSIONS[session_id].cookie == "connect.sid=fresh; other=kept"
