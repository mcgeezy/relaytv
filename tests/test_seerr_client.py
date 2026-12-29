# SPDX-License-Identifier: GPL-3.0-only
from concurrent.futures import ThreadPoolExecutor
import email.message
import io
import json
import threading
import urllib.error
import urllib.request

import pytest

from relaytv_app import config as app_config, state
from relaytv_app.config import SettingsSnapshot
from relaytv_app.integrations import seerr_client


class _Response(io.BytesIO):
    headers = email.message.Message()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


class _RecordingOpener:
    def __init__(self, payload: object):
        self.payload = payload
        self.requests: list[urllib.request.Request] = []

    def open(self, request, timeout):
        self.requests.append(request)
        return _Response(json.dumps(self.payload).encode("utf-8"))


def _config(**overrides) -> seerr_client.SeerrConfig:
    values = {
        "enabled": True,
        "server_url": "https://seerr.example/base",
        "api_key": "super-secret",
        "shared_requests_enabled": False,
        "request_user_id": None,
    }
    values.update(overrides)
    return seerr_client.SeerrConfig(**values)


def test_normalize_server_url_preserves_prefix_and_strips_api_suffix() -> None:
    assert (
        seerr_client.normalize_server_url(" HTTPS://Seerr.Example:443/base/api/v1/ ")
        == "https://seerr.example:443/base"
    )
    with pytest.raises(ValueError):
        seerr_client.normalize_server_url("https://admin:secret@seerr.example")
    with pytest.raises(ValueError):
        seerr_client.normalize_server_url("file:///data/seerr")


def test_config_snapshot_is_immutable_and_normalized() -> None:
    source = {
        "RELAYTV_SEERR_ENABLED": "1",
        "RELAYTV_SEERR_SERVER_URL": "https://seerr.example/api/v1",
        "RELAYTV_SEERR_API_KEY": " secret ",
        "RELAYTV_SEERR_REQUEST_USER_ID": "9",
        "RELAYTV_SEERR_REQUEST_MODE": "caller_session",
    }
    config = seerr_client.SeerrConfig.from_snapshot(SettingsSnapshot(source))
    source["RELAYTV_SEERR_SERVER_URL"] = "https://replacement.example"

    assert config.server_url == "https://seerr.example"
    assert config.api_key == "secret"
    assert config.request_user_id == 9
    assert config.request_mode == "caller_session"
    assert config.configured is True


def test_current_reuses_only_the_same_runtime_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = app_config.RuntimeConfig()
    monkeypatch.setattr(seerr_client, "runtime_config", runtime)
    lookups = []

    def resolve(host: str) -> bool:
        lookups.append(host)
        return False

    monkeypatch.setattr(seerr_client.url_boundary, "has_forbidden_resolved_address", resolve)
    settings = {"RELAYTV_SEERR_SERVER_URL": "https://seerr.example/api/v1"}
    original = runtime.update_values(settings)
    first = seerr_client.SeerrConfig.current()
    assert seerr_client.SeerrConfig.current() is first
    assert lookups == ["seerr.example"]

    replacement = runtime.update_values(settings)
    assert replacement == original and replacement is not original
    second = seerr_client.SeerrConfig.current()
    assert second is not first
    assert seerr_client.SeerrConfig.current() is second
    assert lookups == ["seerr.example", "seerr.example"]

    runtime.set_value("RELAYTV_SEERR_SERVER_URL", "file:///invalid")
    invalid = seerr_client.SeerrConfig.current()
    assert invalid.server_url == ""
    assert invalid.configuration_error
    assert seerr_client.SeerrConfig.current() is invalid


@pytest.mark.parametrize(
    ("replace", "competing_reader"), [(True, False), (True, True), (False, True)]
)
def test_current_rechecks_snapshot_and_cache_after_slow_lookup(
    monkeypatch: pytest.MonkeyPatch, replace: bool, competing_reader: bool
) -> None:
    runtime = app_config.RuntimeConfig()
    monkeypatch.setattr(seerr_client, "runtime_config", runtime)
    resolving = threading.Event()
    release = threading.Event()

    def resolve(host: str) -> bool:
        if not resolving.is_set():
            resolving.set()
            assert release.wait(timeout=5)
        return False

    monkeypatch.setattr(seerr_client.url_boundary, "has_forbidden_resolved_address", resolve)
    runtime.set_value("RELAYTV_SEERR_SERVER_URL", "https://old.example")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(seerr_client.SeerrConfig.current)
        try:
            assert resolving.wait(timeout=5)
            if replace:
                runtime.set_value("RELAYTV_SEERR_SERVER_URL", "https://new.example")
            winner = seerr_client.SeerrConfig.current() if competing_reader else None
        finally:
            release.set()
        result = pending.result(timeout=5)

    assert result.server_url == ("https://new.example" if replace else "https://old.example")
    assert seerr_client.SeerrConfig.current() is result
    if winner is not None:
        assert result is winner


@pytest.mark.parametrize(
    ("request_mode", "shared_enabled", "expected_mode"),
    [
        (None, False, "disabled"),
        (None, True, "shared_admin"),
        ("garbage", True, "shared_admin"),
        ("caller_session", True, "caller_session"),
        ("disabled", True, "disabled"),
    ],
)
def test_seerr_env_defaults_and_live_config_share_request_mode_parsing(
    monkeypatch: pytest.MonkeyPatch,
    request_mode: str | None,
    shared_enabled: bool,
    expected_mode: str,
) -> None:
    monkeypatch.setenv("RELAYTV_SEERR_SHARED_REQUESTS_ENABLED", "1" if shared_enabled else "0")
    if request_mode is None:
        monkeypatch.delenv("RELAYTV_SEERR_REQUEST_MODE", raising=False)
    else:
        monkeypatch.setenv("RELAYTV_SEERR_REQUEST_MODE", request_mode)

    defaults = app_config.seerr_settings_from_env()
    persisted_defaults = state._default_settings()
    live = seerr_client.SeerrConfig.from_snapshot(
        SettingsSnapshot(
            {
                "RELAYTV_SEERR_REQUEST_MODE": request_mode or "",
                "RELAYTV_SEERR_SHARED_REQUESTS_ENABLED": ("1" if shared_enabled else "0"),
            }
        )
    )

    assert defaults["seerr_request_mode"] == expected_mode
    assert persisted_defaults["seerr_request_mode"] == expected_mode
    assert live.request_mode == expected_mode
    assert defaults["seerr_shared_requests_enabled"] is (expected_mode == "shared_admin")


def test_caller_mode_requires_only_server_url() -> None:
    config = seerr_client.SeerrConfig.from_snapshot(
        SettingsSnapshot(
            {
                "RELAYTV_SEERR_ENABLED": "1",
                "RELAYTV_SEERR_SERVER_URL": "https://seerr.example",
                "RELAYTV_SEERR_API_KEY": "",
                "RELAYTV_SEERR_REQUEST_MODE": "caller_session",
            }
        )
    )

    assert config.configured is True
    assert config.api_key == ""


def test_client_keeps_api_key_in_header_and_out_of_url() -> None:
    opener = _RecordingOpener({"version": "3.4.1"})
    client = seerr_client.SeerrClient(_config(), opener=opener)

    assert client.get("/status", query={"checkUpdateAvailable": False}) == {"version": "3.4.1"}
    request = opener.requests[0]
    assert request.full_url == (
        "https://seerr.example/base/api/v1/status?checkUpdateAvailable=false"
    )
    assert request.get_header("X-api-key") == "super-secret"
    assert "super-secret" not in request.full_url


def test_client_percent_encodes_spaces_and_reserved_query_characters() -> None:
    opener = _RecordingOpener({"results": []})
    client = seerr_client.SeerrClient(_config(), opener=opener)

    client.get("/search", query={"query": "the matrix: reloaded (2003)", "page": 1})

    request = opener.requests[0]
    assert request.full_url == (
        "https://seerr.example/base/api/v1/search"
        "?query=the%20matrix%3A%20reloaded%20%282003%29&page=1"
    )
    assert "+" not in request.full_url


def test_cross_origin_redirect_is_rejected_before_secret_can_move() -> None:
    handler = seerr_client._SameOriginRedirectHandler()
    request = urllib.request.Request(
        "https://seerr.example/api/v1/status",
        headers={"X-Api-Key": "super-secret"},
    )

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        handler.redirect_request(
            request,
            io.BytesIO(),
            302,
            "Found",
            email.message.Message(),
            "https://attacker.example/capture",
        )

    assert exc_info.value.code == 502
    assert "super-secret" not in str(exc_info.value)


def test_upstream_auth_error_is_sanitized() -> None:
    class _FailingOpener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                request.full_url,
                401,
                "response mentioned super-secret",
                email.message.Message(),
                io.BytesIO(b'{"apiKey":"super-secret"}'),
            )

    client = seerr_client.SeerrClient(_config(), opener=_FailingOpener())
    with pytest.raises(seerr_client.SeerrError) as exc_info:
        client.get("/auth/me")

    assert exc_info.value.code == "seerr_auth_failed"
    assert "super-secret" not in str(exc_info.value)


def test_binary_request_uses_server_image_proxy_and_captures_safe_metadata() -> None:
    class _BinaryOpener:
        def __init__(self):
            self.request = None

        def open(self, request, timeout):
            self.request = request
            response = _Response(b"jpeg")
            response.headers = email.message.Message()
            response.headers["Content-Type"] = "image/jpeg"
            response.headers["Cache-Control"] = "public, max-age=60"
            response.headers["ETag"] = '"abc"'
            return response

    opener = _BinaryOpener()
    client = seerr_client.SeerrClient(_config(), opener=opener)

    response = client.get_binary("/imageproxy/tmdb/w342/poster.jpg", auth=False)

    assert opener.request.full_url == ("https://seerr.example/base/imageproxy/tmdb/w342/poster.jpg")
    assert opener.request.get_header("X-api-key") is None
    assert response.content == b"jpeg"
    assert response.content_type == "image/jpeg"
    assert response.cache_control == "public, max-age=60"
    assert response.etag == '"abc"'


def test_caller_session_cookie_replaces_api_key_authentication() -> None:
    opener = _RecordingOpener({"id": 7})
    client = seerr_client.SeerrClient(
        _config(api_key="administrator-secret"),
        opener=opener,
        session_cookie="connect.sid=caller-secret",
    )

    client.get("/auth/me")

    request = opener.requests[0]
    assert request.get_header("Cookie") == "connect.sid=caller-secret"
    assert request.get_header("X-api-key") is None


def test_caller_session_unauthorized_is_not_reported_as_api_key_failure() -> None:
    class _FailingOpener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                request.full_url,
                401,
                "expired",
                email.message.Message(),
                io.BytesIO(),
            )

    client = seerr_client.SeerrClient(
        _config(api_key=""),
        opener=_FailingOpener(),
        session_cookie="connect.sid=expired",
    )

    with pytest.raises(seerr_client.SeerrError) as exc_info:
        client.get("/auth/me")

    assert exc_info.value.code == "seerr_session_expired"
    assert exc_info.value.status_code == 401
