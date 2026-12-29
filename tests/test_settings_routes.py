# SPDX-License-Identifier: GPL-3.0-only

import asyncio
import socket
import threading
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from relaytv_app import routes
from relaytv_app.routes import settings as settings_routes
from relaytv_app.main import create_app
from relaytv_app.config import runtime_config


def test_get_settings_route_sanitizes_secret_values(monkeypatch, tmp_path) -> None:
    cookies_path = tmp_path / "cookies.txt"
    cookies_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    monkeypatch.setattr(
        routes.state,
        "get_settings",
        lambda: {
            "jellyfin_password": "secret",
            "jellyfin_api_key": "api-secret",
            "seerr_api_key": "seerr-secret",
            "youtube_cookies_path": str(cookies_path),
            "youtube_use_invidious": 1,
            "youtube_invidious_base": " https://invidious.example ",
            "idle_dashboard_enabled": False,
        },
    )

    client = TestClient(create_app(testing=True))
    response = client.get("/settings")

    assert response.status_code == 200
    body = response.json()
    assert body["jellyfin_password"] == ""
    assert body["jellyfin_api_key"] == ""
    assert body["jellyfin_password_configured"] is True
    assert body["seerr_api_key"] == ""
    assert body["seerr_api_key_configured"] is True
    assert body["jellyfin_api_key_configured"] is True
    assert body["youtube_cookies_path"] == ""
    assert body["youtube_cookies_configured"] is True
    assert body["youtube_use_invidious"] is True
    assert body["youtube_invidious_base"] == "https://invidious.example"
    assert body["idle_dashboard_enabled"] is False
    assert body["idle_notifications_enabled"] is True


def test_settings_apply_response_sanitizes_restarted_media(monkeypatch) -> None:
    current = {"volume": 50}
    restarted = {
        "url": "https://jellyfin.example/Videos/item?api_key=now-secret",
        "provider": "jellyfin",
        "title": "Movie",
        "_resolved_stream": "https://jellyfin.example/stream?api_key=stream-secret",
        "http_headers": {"X-Emby-Token": "header-secret"},
    }

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", dict(restarted), raising=False)
    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "restart_current", lambda: dict(restarted))

    response = TestClient(create_app(testing=True)).post(
        "/settings",
        json={"volume": 60, "apply_now": True},
    )

    assert response.status_code == 200
    assert response.json()["now_playing"] == {
        "url": "https://jellyfin.example/Videos/item",
        "provider": "jellyfin",
        "title": "Movie",
    }
    assert "now-secret" not in response.text
    assert "stream-secret" not in response.text
    assert "header-secret" not in response.text


def test_settings_rejects_disabling_plex_during_active_plex_playback(monkeypatch) -> None:
    current = {"plex_enabled": True, "plex_playback_mode": "auto", "plex_max_bitrate": 0}
    updates: list[dict] = []

    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"provider": "plex", "plex_item_id": "opaque-item"},
        raising=False,
    )
    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(
        routes.state,
        "update_settings",
        lambda patch: updates.append(dict(patch)) or {**current, **patch},
    )
    monkeypatch.setattr(
        routes.player,
        "restart_current",
        lambda: (_ for _ in ()).throw(AssertionError("active Plex must not restart after disable")),
    )

    response = TestClient(create_app(testing=True)).post(
        "/settings",
        json={"plex_enabled": False, "apply_now": True},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "plex_playback_active"
    assert updates == []


def test_plex_only_apply_does_not_restart_another_provider(monkeypatch) -> None:
    current = {"plex_enabled": True, "plex_playback_mode": "auto", "plex_max_bitrate": 0}

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"provider": "youtube", "url": "https://youtube.com/watch?v=example"},
        raising=False,
    )
    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player,
        "restart_current",
        lambda: (_ for _ in ()).throw(AssertionError("Plex settings must not restart YouTube")),
    )

    response = TestClient(create_app(testing=True)).post(
        "/settings",
        json={"plex_playback_mode": "transcode", "apply_now": True},
    )

    assert response.status_code == 200
    assert response.json()["apply_performed"] is False


def test_plex_only_apply_restarts_active_plex_playback(monkeypatch) -> None:
    current = {"plex_enabled": True, "plex_playback_mode": "auto", "plex_max_bitrate": 0}
    restarted = {"provider": "plex", "plex_item_id": "opaque-item"}
    restart_calls: list[bool] = []

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", dict(restarted), raising=False)
    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player,
        "restart_current",
        lambda: restart_calls.append(True) or dict(restarted),
    )

    response = TestClient(create_app(testing=True)).post(
        "/settings",
        json={"plex_playback_mode": "transcode", "apply_now": True},
    )

    assert response.status_code == 200
    assert response.json()["apply_succeeded"] is True
    assert restart_calls == [True]


def test_seerr_api_key_is_write_only_and_requires_explicit_clear(monkeypatch) -> None:
    current = {
        "seerr_enabled": True,
        "seerr_server_url": "https://seerr.example",
        "seerr_api_key": "existing-secret",
    }

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    client = TestClient(create_app(testing=True))

    preserved = client.post("/settings", json={"seerr_api_key": ""})
    assert preserved.status_code == 200
    assert current["seerr_api_key"] == "existing-secret"
    assert preserved.json()["settings"]["seerr_api_key"] == ""
    assert preserved.json()["settings"]["seerr_api_key_configured"] is True

    cleared = client.post("/settings", json={"seerr_api_key_clear": True})
    assert cleared.status_code == 200
    assert current["seerr_api_key"] == ""
    assert cleared.json()["settings"]["seerr_api_key_configured"] is False


def test_seerr_settings_normalize_url_and_reject_credentials(monkeypatch) -> None:
    current: dict[str, object] = {}

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    client = TestClient(create_app(testing=True))

    saved = client.post(
        "/settings",
        json={
            "seerr_enabled": True,
            "seerr_server_url": " HTTPS://Seerr.Example/base/api/v1/ ",
            "seerr_api_key": "new-secret",
        },
    )
    assert saved.status_code == 200
    assert current["seerr_server_url"] == "https://seerr.example/base"
    assert runtime_config.snapshot().raw("RELAYTV_SEERR_API_KEY") == "new-secret"

    rejected = client.post(
        "/settings",
        json={"seerr_server_url": "https://admin:secret@seerr.example"},
    )
    assert rejected.status_code == 400


def test_seerr_request_mode_is_explicit_and_legacy_toggle_migrates(monkeypatch) -> None:
    current: dict[str, object] = {}

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    client = TestClient(create_app(testing=True))

    caller = client.post("/settings", json={"seerr_request_mode": "caller_session"})
    assert caller.status_code == 200
    assert current["seerr_request_mode"] == "caller_session"
    assert current["seerr_shared_requests_enabled"] is False
    assert runtime_config.snapshot().raw("RELAYTV_SEERR_REQUEST_MODE") == "caller_session"

    legacy = client.post("/settings", json={"seerr_shared_requests_enabled": True})
    assert legacy.status_code == 200
    assert current["seerr_request_mode"] == "shared_admin"

    invalid = client.post("/settings", json={"seerr_request_mode": "automatic"})
    assert invalid.status_code == 400


def test_seerr_identity_change_retires_sessions_but_noop_does_not(monkeypatch) -> None:
    current: dict[str, object] = {
        "seerr_enabled": True,
        "seerr_server_url": "https://seerr.example",
        "seerr_request_mode": "caller_session",
    }
    retired = []

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(settings_routes.seerr_sessions, "retire_all", lambda: retired.append(True))
    client = TestClient(create_app(testing=True))

    assert (
        client.post("/settings", json={"seerr_request_mode": "caller_session"}).status_code == 200
    )
    assert retired == []

    assert (
        client.post("/settings", json={"seerr_server_url": "https://new.example"}).status_code
        == 200
    )
    assert retired == [True]


def test_settings_normalize_jellyfin_server_type(monkeypatch) -> None:
    from relaytv_app import state

    assert state._normalize_jellyfin_server_type(" EMBY ") == "emby"
    assert state._normalize_jellyfin_server_type("Jellyfin") == "jellyfin"
    assert state._normalize_jellyfin_server_type("plex") == "jellyfin"
    assert state._normalize_jellyfin_server_type(None) == "jellyfin"
    assert state._default_settings()["jellyfin_server_type"] == "jellyfin"

    monkeypatch.setattr(state, "_atomic_write_json", lambda path, payload: True)
    assert (
        state.update_settings({"jellyfin_server_type": " EMBY "})["jellyfin_server_type"] == "emby"
    )
    assert (
        state.update_settings({"jellyfin_server_type": "bogus"})["jellyfin_server_type"]
        == "jellyfin"
    )


def test_settings_normalize_plex_playback_mode() -> None:
    from relaytv_app import state

    assert state._normalize_plex_playback_mode(" DIRECT ") == "direct"
    assert state._normalize_plex_playback_mode("transcode") == "transcode"
    assert state._normalize_plex_playback_mode("unexpected") == "auto"
    assert state._default_settings()["plex_playback_mode"] == "auto"
    assert state._normalize_plex_max_bitrate("8000") == 8000
    assert state._normalize_plex_max_bitrate(1234) == 0
    assert state._default_settings()["plex_max_bitrate"] == 0


def test_settings_api_key_omission_preserves_and_explicit_values_replace_or_clear(
    monkeypatch,
) -> None:
    stored: dict[str, object] = {
        "jellyfin_enabled": True,
        "jellyfin_server_url": "https://jf.example",
        "jellyfin_api_key": "old-key",
        "jellyfin_username": "",
        "jellyfin_password": "",
    }
    patches: list[dict[str, object]] = []

    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(stored))

    def update(patch: dict[str, object]) -> dict[str, object]:
        patches.append(dict(patch))
        stored.update(patch)
        return dict(stored)

    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.jellyfin_receiver, "connect", lambda **kwargs: None)

    client = TestClient(create_app(testing=True))

    preserved = client.post("/settings", json={"jellyfin_server_url": "https://jf.example"})
    replaced = client.post("/settings", json={"jellyfin_api_key": "new-key"})
    cleared = client.post("/settings", json={"jellyfin_api_key": ""})

    assert preserved.status_code == 200
    assert "jellyfin_api_key" not in patches[0]
    assert replaced.status_code == 200
    assert patches[1]["jellyfin_api_key"] == "new-key"
    assert cleared.status_code == 200
    assert patches[2]["jellyfin_api_key"] == ""
    assert replaced.json()["settings"]["jellyfin_api_key"] == ""
    assert replaced.json()["settings"]["jellyfin_api_key_configured"] is True
    assert cleared.json()["settings"]["jellyfin_api_key_configured"] is False


def test_settings_rejects_unknown_jellyfin_auth_mode(monkeypatch) -> None:
    monkeypatch.setattr(routes.state, "get_settings", lambda: {})
    client = TestClient(create_app(testing=True))

    response = client.post("/settings", json={"jellyfin_auth_mode": "automatic"})

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid Jellyfin authentication mode"


def test_youtube_cookies_routes_upload_and_clear(monkeypatch, tmp_path) -> None:
    updates: list[dict[str, object]] = []
    target = tmp_path / "cookies.txt"

    monkeypatch.setenv("RELAYTV_YTDLP_COOKIES_UPLOAD_PATH", str(target))
    monkeypatch.setattr(
        routes.state, "update_settings", lambda patch: updates.append(dict(patch)) or dict(patch)
    )

    client = TestClient(create_app(testing=True))
    upload = client.post(
        "/settings/youtube/cookies",
        json={
            "cookies_text": "# Netscape HTTP Cookie File\n.example\tTRUE\t/\tFALSE\t0\tname\tvalue\n"
        },
    )

    assert upload.status_code == 200
    assert target.read_text(encoding="utf-8").endswith("name\tvalue\n")
    assert runtime_config.snapshot().raw("RELAYTV_YTDLP_COOKIES") == str(target)
    assert updates[-1] == {"youtube_cookies_path": str(target)}
    assert upload.json()["settings"]["youtube_cookies_path"] == ""

    clear = client.post("/settings/youtube/cookies/clear")

    assert clear.status_code == 200
    assert runtime_config.snapshot().raw("RELAYTV_YTDLP_COOKIES") == ""
    assert updates[-1] == {"youtube_cookies_path": ""}


def test_update_settings_ytdlp_auto_update_toggle_syncs_and_kicks(monkeypatch) -> None:
    from relaytv_app import ytdlp_update

    updates: list[dict[str, object]] = []
    kicks: list[bool] = []

    runtime_config.set_value("RELAYTV_YTDLP_AUTO_UPDATE", "0")
    monkeypatch.setattr(routes.state, "get_settings", lambda: {})
    monkeypatch.setattr(
        routes.state,
        "update_settings",
        lambda patch: updates.append(dict(patch)) or dict(patch),
    )
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(ytdlp_update, "kick_async", lambda *, force=False: kicks.append(force))

    client = TestClient(create_app(testing=True))
    enable = client.post("/settings", json={"ytdlp_auto_update_enabled": True})

    assert enable.status_code == 200
    body = enable.json()
    assert body["settings"]["ytdlp_auto_update_enabled"] is True
    assert "ytdlp_auto_update_enabled" in body["live_applied"]
    assert updates[-1] == {"ytdlp_auto_update_enabled": True}
    assert runtime_config.snapshot().raw("RELAYTV_YTDLP_AUTO_UPDATE") == "1"
    # Turning the toggle on runs an immediate forced check.
    assert kicks == [True]

    disable = client.post("/settings", json={"ytdlp_auto_update_enabled": False})

    assert disable.status_code == 200
    assert disable.json()["settings"]["ytdlp_auto_update_enabled"] is False
    assert runtime_config.snapshot().raw("RELAYTV_YTDLP_AUTO_UPDATE") == "0"
    # Disabling (or re-saving while already on) does not kick another check.
    assert kicks == [True]


def test_update_settings_route_rejects_invidious_without_server(monkeypatch) -> None:
    monkeypatch.setattr(routes.state, "get_settings", lambda: {})

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/settings", json={"youtube_use_invidious": True, "youtube_invidious_base": "not-a-url"}
    )

    assert response.status_code == 400
    assert (
        response.json()["detail"]
        == "YouTube Invidious server is required when Invidious mode is enabled"
    )


def test_update_settings_route_syncs_runtime_env_and_live_settings(monkeypatch) -> None:
    updates: list[dict[str, object]] = []
    cec_stops: list[bool] = []
    cleanup_calls: list[dict[str, object]] = []
    idle_syncs: list[bool] = []

    monkeypatch.setenv("RELAYTV_CEC", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setattr(routes.state, "get_settings", lambda: {"cec_enabled": "1"})
    monkeypatch.setattr(
        routes.state,
        "update_settings",
        lambda patch: (
            updates.append(dict(patch))
            or {
                "cec_enabled": "0",
                "quality_mode": "auto_profile",
                "uploads": {"max_size_gb": 2.5, "retention_hours": 48},
                "idle_dashboard_enabled": False,
            }
        ),
    )
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "stop_cec_monitor", lambda: cec_stops.append(True))
    monkeypatch.setattr(routes.player, "start_cec_monitor", lambda: None)
    monkeypatch.setattr(
        routes.upload_store,
        "cleanup_uploads",
        lambda settings: cleanup_calls.append(dict(settings)) or {},
    )
    monkeypatch.setattr(
        routes, "_sync_idle_visual_surfaces_after_settings", lambda: idle_syncs.append(True)
    )

    client = TestClient(create_app(testing=True))
    response = client.post(
        "/settings",
        json={
            "cec_enabled": "0",
            "quality_mode": "auto_profile",
            "uploads": {"max_size_gb": 2.5, "retention_hours": 48},
            "idle_dashboard_enabled": False,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert "cec_enabled" in body["live_applied"]
    assert "idle_dashboard_enabled" in body["live_applied"]
    assert updates[-1]["cec_enabled"] == "0"
    assert runtime_config.snapshot().raw("RELAYTV_CEC") == "0"
    assert runtime_config.snapshot().raw("RELAYTV_CEC_ENABLED") == "0"
    assert runtime_config.snapshot().raw("RELAYTV_QUALITY_MODE") == "auto_profile"
    assert runtime_config.snapshot().raw("YTDLP_FORMAT") == ""
    assert runtime_config.snapshot().raw("RELAYTV_UPLOAD_MAX_SIZE_GB") == "2.5"
    assert runtime_config.snapshot().raw("RELAYTV_UPLOAD_RETENTION_HOURS") == "48"
    assert runtime_config.snapshot().raw("RELAYTV_IDLE_DASHBOARD_ENABLED") == "0"
    assert cec_stops == [True]
    assert cleanup_calls
    assert idle_syncs == [True]


def test_settings_locale_and_clock_format_defaults_updates_and_normalization(monkeypatch) -> None:
    from relaytv_app import state

    monkeypatch.delenv("RELAYTV_LOCALE", raising=False)
    monkeypatch.delenv("RELAYTV_CLOCK_FORMAT", raising=False)
    monkeypatch.delenv("RELAYTV_I18N_PSEUDO", raising=False)

    defaults = state._default_settings()
    assert defaults["locale"] == "auto"
    assert defaults["clock_format"] == "auto"

    monkeypatch.setattr(state, "_atomic_write_json", lambda path, payload: True)
    assert state.update_settings({"locale": " pt_br ", "clock_format": " 24H "})["locale"] == "pt-BR"
    assert state.get_settings()["clock_format"] == "24h"
    assert state.update_settings({"locale": "../bad!!", "clock_format": "bogus"})["locale"] == "auto"
    assert state.get_settings()["clock_format"] == "auto"
    assert state.update_settings({"locale": "x-pseudo"})["locale"] == "auto"

    current: dict[str, object] = {"locale": "auto", "clock_format": "auto"}

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    client = TestClient(create_app(testing=True))

    initial = client.get("/settings")
    assert initial.status_code == 200
    assert initial.json()["locale"] == "auto"
    assert initial.json()["clock_format"] == "auto"

    updated = client.post("/settings", json={"locale": "es_419", "clock_format": "24h"})
    assert updated.status_code == 200
    body = updated.json()
    assert body["settings"]["locale"] == "es-419"
    assert body["settings"]["clock_format"] == "24h"
    assert "locale" in body["live_applied"]
    assert "clock_format" in body["live_applied"]
    assert runtime_config.snapshot().raw("RELAYTV_LOCALE") == "es-419"
    assert runtime_config.snapshot().raw("RELAYTV_CLOCK_FORMAT") == "24h"

    normalized = client.post("/settings", json={"locale": "not a locale!", "clock_format": "99h"})
    assert normalized.status_code == 200
    assert normalized.json()["settings"]["locale"] == "auto"
    assert normalized.json()["settings"]["clock_format"] == "auto"
    assert runtime_config.snapshot().raw("RELAYTV_LOCALE") == "auto"
    assert runtime_config.snapshot().raw("RELAYTV_CLOCK_FORMAT") == "auto"


def test_non_playback_and_cross_provider_apply_now_do_not_restart_stream(monkeypatch) -> None:
    current: dict[str, object] = {
        "youtube_invidious_base": "https://invidious.example",
        "seerr_server_url": "https://seerr.example",
    }
    mpv_sets: list[tuple[str, object]] = []
    restarts: list[str] = []

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"provider": "youtube", "url": "https://youtube.com/watch?v=abc"},
        raising=False,
    )
    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player,
        "mpv_set",
        lambda prop, val: mpv_sets.append((prop, val)) or True,
    )
    monkeypatch.setattr(
        routes.player,
        "restart_current",
        lambda: restarts.append("restarted") or dict(routes.state.NOW_PLAYING),
    )

    client = TestClient(create_app(testing=True))

    # 1. Saving non-playback / other-provider settings with apply_now=True leaves YouTube uninterrupted.
    res = client.post(
        "/settings",
        json={
            "clock_format": "24h",
            "weather": {"forecast_days": 3, "latitude": 47.6, "longitude": -122.3},
            "iptv_enabled": True,
            "seerr_enabled": True,
            "jellyfin_playback_mode": "transcode",
            "apply_now": True,
        },
    )
    assert res.status_code == 200
    assert res.json()["apply_performed"] is False
    assert restarts == []
    assert "jellyfin_playback_mode" in res.json()["live_applied"]

    # 2. Changing YouTube Invidious routing while playing YouTube DOES restart playback.
    res_yt = client.post(
        "/settings",
        json={"youtube_use_invidious": True, "apply_now": True},
    )
    assert res_yt.status_code == 200
    assert res_yt.json()["apply_performed"] is True
    assert restarts == ["restarted"]

    # 3. Conversely, YouTube Invidious routing does NOT restart active Jellyfin playback,
    # while jellyfin_playback_mode DOES restart active Jellyfin playback.
    restarts.clear()
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"provider": "jellyfin", "url": "https://jf.example/Videos/1"},
        raising=False,
    )
    res_cross = client.post(
        "/settings",
        json={"youtube_use_invidious": False, "apply_now": True},
    )
    assert res_cross.status_code == 200
    assert res_cross.json()["apply_performed"] is False
    assert restarts == []

    res_jf = client.post(
        "/settings",
        json={"jellyfin_playback_mode": "direct", "apply_now": True},
    )
    assert res_jf.status_code == 200
    assert res_jf.json()["apply_performed"] is True
    assert restarts == ["restarted"]


def test_apply_now_while_idle_still_applies_live_runtime_audio_and_volume(monkeypatch) -> None:
    current: dict[str, object] = {}
    mpv_sets: list[tuple[str, object]] = []
    synced_audio: list[str] = []
    synced_vol: list[float] = []

    def update(patch):
        current.update(patch)
        return dict(current)

    monkeypatch.setattr(routes.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(current))
    monkeypatch.setattr(routes.state, "update_settings", update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: True)
    monkeypatch.setattr(
        routes.player,
        "mpv_set",
        lambda prop, val: mpv_sets.append((prop, val)) or True,
    )
    monkeypatch.setattr(
        routes.player,
        "note_settings_audio_synced",
        lambda _s, dev: synced_audio.append(dev),
    )
    monkeypatch.setattr(
        routes.player,
        "note_settings_volume_synced",
        lambda vol: synced_vol.append(vol),
    )

    client = TestClient(create_app(testing=True))
    res = client.post(
        "/settings",
        json={
            "audio_device": "alsa/hdmi:CARD=PCH,DEV=0",
            "volume": 45,
            "apply_now": True,
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["apply_performed"] is False
    assert "audio_device" in body["live_applied"]
    assert "volume" in body["live_applied"]
    assert ("volume", 45.0) in mpv_sets
    assert ("audio-device", "alsa/hdmi:CARD=PCH,DEV=0") in mpv_sets
    assert synced_audio == ["alsa/hdmi:CARD=PCH,DEV=0"]
    assert synced_vol == [45.0]


@pytest.mark.parametrize("enabled", [True, False])
def test_full_settings_save_skips_unchanged_work_and_repairs_receiver(
    monkeypatch, tmp_path, enabled,
):
    state = routes.state
    stored = {
        **state._default_settings(),
        "jellyfin_enabled": enabled, "jellyfin_server_url": "http://jf.local",
        "jellyfin_auth_mode": "shared_api_key", "jellyfin_api_key": "stored",
        "jellyfin_user_id": "user", "seerr_enabled": True,
        "seerr_server_url": "http://seerr.local", "youtube_use_invidious": True,
        "youtube_invidious_base": "http://video.local",
    }
    monkeypatch.setattr(state, "SETTINGS", stored)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: False)
    status = {"enabled": enabled, "running": enabled}
    receiver = settings_routes.jellyfin_receiver
    monkeypatch.setattr(receiver, "status", lambda: status.copy())
    effects = Mock()
    for method in ("connect", "disconnect", "refresh_catalog_profile", "set_device_identity",
                   "set_server_type"):
        monkeypatch.setattr(receiver, method, getattr(effects, method))
    monkeypatch.setattr(routes.upload_store, "cleanup_uploads", effects.cleanup)
    monkeypatch.setattr(routes.player, "refresh_drm_idle_qr", effects.qr)
    monkeypatch.setattr(routes, "_sync_idle_visual_surfaces_after_settings", effects.idle)
    client = TestClient(create_app(testing=True))
    monkeypatch.setattr(socket, "getaddrinfo", effects.resolve)
    effects.resolve.return_value = []
    form = {k: stored[k] for k in (
        "device_name", "locale", "clock_format", "quality_mode", "quality_cap", "volume",
        "audio_lang", "sub_lang", "youtube_use_invidious", "youtube_invidious_base",
        "idle_dashboard_enabled", "idle_notifications_enabled", "idle_qr_enabled",
        "idle_qr_size", "idle_panels", "weather", "uploads", "iptv_enabled",
        "jellyfin_enabled", "jellyfin_server_url", "jellyfin_auth_mode", "jellyfin_username",
        "jellyfin_user_id", "jellyfin_audio_lang", "jellyfin_sub_lang", "jellyfin_server_type",
        "jellyfin_playback_mode", "seerr_enabled", "seerr_server_url", "seerr_request_mode",
        "tv_takeover_enabled", "tv_takeover_mode", "tv_remote_enabled", "tv_remote_mapping",
    )}
    for volume in (form["volume"], 43.0):
        response = client.post("/settings", json={**form, "volume": volume})
        assert response.status_code == 200
        assert response.json()["settings"]["volume"] == volume
        assert not response.json()["live_apply_failed"]
        assert effects.mock_calls == []

    status["running"] = not enabled
    assert client.post("/settings", json=form).status_code == 200
    (effects.connect if enabled else effects.disconnect).assert_called_once()
    effects.reset_mock()
    status["running"] = enabled
    status["enabled"] = not enabled
    assert client.post("/settings", json=form).status_code == 200
    (effects.connect if enabled else effects.disconnect).assert_called_once()

    effects.reset_mock()
    status["enabled"] = enabled
    response = client.post("/settings", json={
        **form, "uploads": {"max_size_gb": 3, "retention_hours": 7},
        "jellyfin_user_id": "other", "idle_qr_size": 211,
        "idle_notifications_enabled": not form["idle_notifications_enabled"],
    })
    assert response.status_code == 200
    effects.refresh_catalog_profile.assert_called_once()
    effects.cleanup.assert_called_once()
    effects.idle.assert_called_once()
    effects.qr.assert_called_once()
    effects.connect.assert_not_called()
    effects.disconnect.assert_not_called()
    effects.resolve.assert_not_called()

    if enabled:
        assert client.post("/settings", json={**form, "jellyfin_api_key": "new"}).is_success
        assert effects.connect.call_args.kwargs["api_key"] == "new"


@pytest.mark.parametrize(("flag", "url"), [
    ("jellyfin_enabled", "jellyfin_server_url"),
    ("seerr_enabled", "seerr_server_url"),
    ("youtube_use_invidious", "youtube_invidious_base"),
])
@pytest.mark.parametrize("enable_only", [False, True])
def test_settings_checks_dns_on_url_change_or_enable(monkeypatch, flag, url, enable_only):
    client = TestClient(create_app(testing=True))
    old = {url: "http://old.local", flag: not enable_only}
    monkeypatch.setattr(routes.state, "get_settings", lambda: old.copy())
    save = Mock()
    monkeypatch.setattr(routes.state, "update_settings", save)
    dns = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))])
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    patch = {flag: True} if enable_only else {url: "http://new.local"}
    response = client.post("/settings", json=patch)
    assert response.status_code == 400
    assert dns.call_args.args[0] == ("old.local" if enable_only else "new.local")
    save.assert_not_called()


@pytest.mark.parametrize(("mode", "secret"), [
    ("shared_api_key", "jellyfin_api_key"),
    ("user_login", "jellyfin_password"),
])
def test_explicit_jellyfin_secret_retry_reconnects_once(monkeypatch, tmp_path, mode, secret):
    form = {
        "jellyfin_enabled": True, "jellyfin_server_url": "http://jf.example",
        "jellyfin_username": "user", "jellyfin_auth_mode": mode,
    }
    monkeypatch.setattr(routes.state, "SETTINGS", {**form, secret: "same-secret"})
    monkeypatch.setattr(routes.state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: False)
    receiver = settings_routes.jellyfin_receiver
    monkeypatch.setattr(receiver, "status", lambda: {"enabled": True, "running": True})
    connect = Mock()
    monkeypatch.setattr(receiver, "connect", connect)
    client = TestClient(create_app(testing=True))
    assert client.post("/settings", json=form).is_success
    connect.assert_not_called()
    response = client.post("/settings", json={**form, secret: "same-secret"})
    assert response.is_success and "same-secret" not in response.text
    connect.assert_called_once()
    assert connect.call_args.kwargs["auth_mode"] == mode
    assert client.post("/settings", json=form).is_success
    connect.assert_called_once()


@pytest.mark.anyio
async def test_idle_socket_stall_allows_concurrent_settings_save(monkeypatch, tmp_path):
    monkeypatch.setattr(routes.state, "SETTINGS", {"clock_format": "12h"})
    monkeypatch.setattr(routes.state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: False)
    monkeypatch.setattr(routes.player, "QT_SHELL_PROC", Mock(poll=lambda: None))
    entered, release = threading.Event(), threading.Event()
    waited = []

    def stall(*args, **kwargs):
        entered.set()
        waited.append(release.wait(4))
        raise OSError("shell closed")

    monkeypatch.setattr(routes.player.qt_control_ipc, "send_control_command_socket", stall)
    transport = httpx.ASGITransport(app=create_app(testing=True))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        saving = asyncio.create_task(client.post("/settings", json={"clock_format": "24h"}))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert routes.player.QT_SHELL_LOCK.acquire(blocking=False)
            routes.player.QT_SHELL_LOCK.release()
            other = await asyncio.wait_for(client.post("/settings", json={"volume": 57}), 2)
            assert other.json()["settings"]["clock_format"] == "24h"
            assert not saving.done()
        finally:
            release.set()
            response = await saving
        assert response.is_success
        assert waited == [True]


def test_idle_notification_requires_success_and_running_shell_without_file_fallback(
    monkeypatch, tmp_path,
):
    player = routes.player
    control = tmp_path / "control.json"
    control.write_text("pending playback command")
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_CONTROL_FILE", str(control))
    monkeypatch.setattr(routes.state, "SETTINGS", {"clock_format": "12h"})
    monkeypatch.setattr(routes.state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "can_apply_live_runtime_settings", lambda: False)
    monkeypatch.setattr(player, "QT_SHELL_PROC", None)
    start = Mock()
    monkeypatch.setattr(player, "_start_qt_shell", start)
    send = Mock(wraps=player.qt_control_ipc.send_control_command_socket)
    monkeypatch.setattr(player.qt_control_ipc, "send_control_command_socket", send)
    client = TestClient(create_app(testing=True), raise_server_exceptions=False)
    assert client.post("/settings", json={"clock_format": "24h"}).is_success
    start.assert_not_called()
    send.assert_not_called()

    monkeypatch.setattr(player, "QT_SHELL_PROC", Mock(poll=lambda: None))
    with monkeypatch.context() as patch:
        patch.setattr(routes.state, "update_settings", Mock(side_effect=OSError("disk full")))
        assert client.post("/settings", json={"clock_format": "12h"}).status_code == 500
    send.assert_not_called()
    assert client.post("/settings", json={"clock_format": "12h"}).is_success
    send.assert_called_once()
    assert control.read_text() == "pending playback command"
    start.assert_not_called()


@pytest.mark.parametrize("slow", [
    "audio", "connector", "probe", "disconnect", "connect_api", "disconnect_api",
])
def test_settings_waits_only_serialize_conflicting_writers(monkeypatch, tmp_path, slow):
    from concurrent.futures import ThreadPoolExecutor

    stored = {
        **routes.state._default_settings(), "audio_device": "alsa/old", "volume": 70,
        "jellyfin_enabled": True, "jellyfin_server_url": "http://192.0.2.11",
        "jellyfin_auth_mode": "shared_api_key", "jellyfin_api_key": "saved",
    }
    monkeypatch.setattr(routes.state, "SETTINGS", stored.copy())
    monkeypatch.setattr(routes.state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: True)
    monkeypatch.setattr(routes.player, "note_settings_volume_synced", Mock())
    monkeypatch.setattr(routes.player, "note_settings_audio_synced", Mock())
    monkeypatch.setattr(routes.player, "QT_SHELL_PROC", None)
    monkeypatch.setattr(routes, "_ui_event_push_jellyfin", Mock())
    monkeypatch.setattr(routes, "_reset_jellyfin_command_state", Mock())
    receiver = settings_routes.jellyfin_receiver
    monkeypatch.setattr(receiver, "status", lambda: {"enabled": True, "running": True})
    monkeypatch.setattr(receiver, "_STATUS", receiver._STATUS.copy())
    monkeypatch.setattr(receiver, "mark_error", Mock())
    started, release = threading.Event(), threading.Event()
    next_action = threading.Event()
    queued = threading.Event()
    wait = settings_routes._effects_changed.wait

    def on_conflict(timeout=None):
        queued.set()
        return wait(timeout)

    monkeypatch.setattr(settings_routes._effects_changed, "wait", on_conflict)
    order = []

    def action(value):
        if not started.is_set():
            started.set()
            if not release.wait(5):
                raise TimeoutError("competing save did not finish")
        else:
            next_action.set()
        order.append(value)

    def mpv_set(prop, value):
        if prop == "audio-device":
            action(value)
        return True

    def probe(url):
        action(url)
        return {"ok": False}

    def connect(**kwargs):
        # Run the real identity probe path without starting a receiver worker.
        receiver._run_detection(kwargs["server_url"])
        return {}

    monkeypatch.setattr(routes.player, "mpv_set", mpv_set)
    monkeypatch.setattr(receiver, "detect_server_type", probe)
    monkeypatch.setattr(receiver, "connect", connect)
    monkeypatch.setattr(receiver, "disconnect", lambda: action("disconnect") or {})
    client = TestClient(create_app(testing=True))
    form = {k: stored[k] for k in (
        "locale", "clock_format", "volume", "audio_device", "jellyfin_enabled",
        "jellyfin_auth_mode", "jellyfin_server_url",
    )}
    url = stored["jellyfin_server_url"]
    later_path = "/settings"
    if slow == "connector":
        first = {**form, "audio_device": "auto"}
        monkeypatch.setattr(routes.player, "_effective_audio_device", lambda: "alsa/detected")
        later = {"drm_connector": "HDMI-A-2"}
        expected = ["alsa/detected"]
    elif slow == "audio":
        first = {**form, "audio_device": "alsa/one"}
        later = {"audio_device": "alsa/two"}
        expected = ["alsa/one", "alsa/two"]
    elif slow in ("disconnect", "connect_api"):
        first = {**form, "jellyfin_enabled": False}
        if slow == "connect_api":
            later_path = "/integrations/jellyfin/connect"
            later = {"server_url": url, "api_key": "new"}
        else:
            later = {"jellyfin_enabled": True, "jellyfin_api_key": "new"}
        expected = ["disconnect", url]
    else:
        first = {**form, "jellyfin_api_key": "saved"}
        if slow == "disconnect_api":
            # A credential-only retry and the direct disconnect use different
            # keys but still affect the same receiver.
            first = {"jellyfin_api_key": "saved"}
            later_path = "/integrations/jellyfin/disconnect"
            later = {}
        else:
            # Repointing clears credentials before the new origin can run.
            later = {"jellyfin_server_url": "http://192.0.2.12"}
        expected = [url, "disconnect"]

    with ThreadPoolExecutor(3) as pool:
        saving = pool.submit(client.post, "/settings", json=first)
        try:
            assert started.wait(2)
            assert settings_routes._SETTINGS_APPLY_LOCK.acquire(blocking=False)
            settings_routes._SETTINGS_APPLY_LOCK.release()
            conflict = pool.submit(client.post, later_path, json=later)
            assert queued.wait(2), "conflicting request did not wait its turn"
            # A completed volume action and a persisted locale are independent
            # of the outstanding device command or identity probe.
            other = pool.submit(client.post, "/settings", json={"volume": 33, "locale": "es"})
            assert other.result(timeout=2).is_success
            assert not next_action.is_set()
            assert not saving.done() and not conflict.done()
        finally:
            release.set()
        response = saving.result(timeout=2)
        assert response.is_success and not response.json()["live_apply_failed"]
        assert conflict.result(timeout=2).is_success
    assert order == expected
    current = routes.state.get_settings()
    assert current["locale"] == "es" and current["volume"] == 33
    if slow == "audio":
        assert current["audio_device"] == runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "alsa/two"
        assert routes.player.note_settings_audio_synced.call_args.args[1] == "alsa/two"
    elif slow == "probe":
        assert current["jellyfin_api_key"] == ""
        assert runtime_config.snapshot().raw("RELAYTV_JELLYFIN_API_KEY") == ""
    elif slow == "disconnect":
        assert current["jellyfin_enabled"] and current["jellyfin_api_key"] == "new"


def test_slow_url_validation_allows_unrelated_save_and_releases_failed_writer(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(routes.state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(routes.state, "SETTINGS", routes.state._default_settings())
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: False)
    entered, release = threading.Event(), threading.Event()

    def resolve(host, *args, **kwargs):
        entered.set()
        assert release.wait(4)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]

    client = TestClient(create_app(testing=True))
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with ThreadPoolExecutor(2) as pool:
        validating = pool.submit(client.post, "/settings", json={"seerr_server_url": "http://old.local"})
        try:
            assert entered.wait(2)
            assert pool.submit(client.post, "/settings", json={"volume": 39}).result(2).is_success
        finally:
            release.set()
        assert validating.result(2).status_code == 400
    assert not settings_routes._pending_effects
    assert routes.state.get_settings()["volume"] == 39


def test_unchanged_audio_in_form_skips_mpv_but_can_be_reapplied(monkeypatch, tmp_path):
    device = {"audio_device": "alsa/usb"}
    monkeypatch.setattr(routes.state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(routes.state, "SETTINGS", {**routes.state._default_settings(), **device})
    monkeypatch.setattr(routes.state, "NOW_PLAYING", None)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: True)
    monkeypatch.setattr(routes.player, "note_settings_audio_synced", Mock())
    command = Mock()
    monkeypatch.setattr(routes.player, "mpv_set", command)
    client = TestClient(create_app(testing=True))
    form = {**device, "clock_format": "24h"}
    assert client.post("/settings", json=form).is_success
    command.assert_not_called()
    for patch in (device, {**form, "apply_now": True}):
        assert client.post("/settings", json=patch).is_success
        command.assert_called_once_with("audio-device", "alsa/usb")
        command.reset_mock()

    # An unchanged Auto selection may resolve to a different device when
    # the form also changes the DRM connector.
    monkeypatch.setattr(routes.player, "_effective_audio_device", lambda: "alsa/detected")
    monkeypatch.setitem(routes.state.SETTINGS, "audio_device", "auto")
    monkeypatch.setitem(routes.state.SETTINGS, "drm_connector", "HDMI-A-1")
    assert client.post("/settings", json={"audio_device": "auto", "drm_connector": "HDMI-A-2"}).is_success
    command.assert_called_once_with("audio-device", "alsa/detected")


@pytest.mark.parametrize(("url_key", "enable_key"), [
    ("seerr_server_url", "seerr_enabled"),
    ("youtube_invidious_base", "youtube_use_invidious"),
])
def test_enable_waits_for_validated_origin_and_does_not_reuse_old_secret(
    monkeypatch, tmp_path, url_key, enable_key,
):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(routes.state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(routes.state, "SETTINGS", {
        **routes.state._default_settings(), enable_key: False, url_key: "http://old.local",
        "seerr_api_key": "old-secret",
    })
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: False)
    monkeypatch.setattr(settings_routes.seerr_sessions, "retire_all", Mock())
    entered, release, queued = threading.Event(), threading.Event(), threading.Event()
    hosts = []

    def resolve(host, *args, **kwargs):
        hosts.append(host)
        entered.set()
        assert release.wait(5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.15", 80))]

    wait = settings_routes._effects_changed.wait

    def on_conflict(timeout=None):
        queued.set()
        return wait(timeout)

    client = TestClient(create_app(testing=True))
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(settings_routes._effects_changed, "wait", on_conflict)
    with ThreadPoolExecutor(2) as pool:
        saving = pool.submit(client.post, "/settings", json={url_key: "http://new.local"})
        try:
            assert entered.wait(2)
            enabling = pool.submit(client.post, "/settings", json={enable_key: True})
            assert queued.wait(2)
            assert hosts == ["new.local"]
        finally:
            release.set()
        assert saving.result(2).is_success and enabling.result(2).is_success
    assert len(hosts) >= 2 and set(hosts) == {"new.local"}
    current = routes.state.get_settings()
    assert current[enable_key] and current[url_key] == "http://new.local"
    if url_key == "seerr_server_url":
        assert not current["seerr_api_key"]
