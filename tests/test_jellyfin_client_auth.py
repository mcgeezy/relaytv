# SPDX-License-Identifier: GPL-3.0-only
"""Client login and shared casting must work at the same time."""

import json

import pytest

from relaytv_app import state
from relaytv_app.config import runtime_config
from relaytv_app.integrations import jellyfin_receiver as receiver


@pytest.fixture
def shared_client(monkeypatch):
    monkeypatch.setattr(
        receiver,
        "_STATUS",
        {
            **receiver._STATUS,
            "enabled": True,
            "running": True,
            "connected": True,
            "server_url": "http://jf.example",
            "device_id": "tv-device",
            "auth_mode": "shared_api_key",
            "api_key_configured": True,
            "auth_user_configured": True,
            "authenticated": False,
            "auth_user_id": "",
            "last_auth_ok": None,
            "last_register_ok": True,
        },
    )
    for name, value in {
        "_AUTH_MODE": "shared_api_key",
        "_API_KEY": "cast-key",
        "_AUTH_USERNAME": "viewer",
        "_AUTH_PASSWORD": "password",
        "_ACCESS_TOKEN": "",
        "_AUTH_USER_ID": "",
        "_AUTH_SESSION_ID": "",
    }.items():
        monkeypatch.setattr(receiver, name, value)
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(receiver, "_preferred_catalog_user_id", lambda: "")
    monkeypatch.setattr(receiver, "_control_socket_status", lambda: {})
    # Keep the auth interleaving isolated from the asynchronous thumbnail
    # worker, which also uses urllib.request and can otherwise append a later
    # unrelated request to this fixture's shared recorder.
    monkeypatch.setattr(receiver, "attach_local_thumbnail", lambda item: item)
    runtime_config.set_value("RELAYTV_JELLYFIN_AUTH_ENABLED", "1")
    receiver._catalog_cache_clear()
    requests = []

    class Response:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit: int = -1):
            return json.dumps(self.body).encode()

    def urlopen(req, timeout=5):
        requests.append(req)
        if req.full_url.endswith("AuthenticateByName"):
            assert json.loads(req.data) == {"Username": "viewer", "Pw": "password"}
            return Response({"AccessToken": "client-token", "User": {"Id": "viewer-id"}})
        return Response({"Id": "movie", "Name": "Movie", "Type": "Movie"})

    monkeypatch.setattr(receiver._urlrequest, "urlopen", urlopen)
    yield requests
    receiver._catalog_cache_clear()


def test_shared_cast_authenticates_client_and_keeps_request_roles_separate(shared_client):
    receiver._ensure_authentication()
    assert receiver.status()["authenticated"] is True
    assert receiver.status()["catalog_auth_source"] == "user_session"
    assert receiver.status()["cast_target_scope"] == "shared"
    assert receiver.status()["catalog_user_id"] == "viewer-id"
    assert receiver.control_token() == "cast-key"
    assert receiver.catalog_token() == "client-token"
    assert 'DeviceId="tv-device-client"' in shared_client[0].get_header("X-emby-authorization")

    assert receiver.get_item_metadata("movie")["title"] == "Movie"
    metadata = shared_client[-1]
    assert metadata.full_url == "http://jf.example/Users/viewer-id/Items/movie"
    assert metadata.get_header("X-emby-token") == "client-token"
    assert 'DeviceId="tv-device-client"' in metadata.get_header("X-emby-authorization")
    # Catalog detail/playback-info share this HTTP helper.
    receiver._get_json("http://jf.example/Users/viewer-id/Items", token="client-token")
    assert 'DeviceId="tv-device-client"' in shared_client[-1].get_header("X-emby-authorization")

    assert receiver.send_playback_start_once({"ItemId": "movie"})["ok"] is True
    control = shared_client[-1]
    assert control.get_header("X-emby-token") == "cast-key"
    assert 'DeviceId="tv-device"' in control.get_header("X-emby-authorization")


def test_pending_and_failed_client_login_never_fall_back_to_admin_key(shared_client, monkeypatch):
    assert receiver.catalog_token() == ""
    assert receiver._request_context().catalog_token == ""
    assert receiver.status()["catalog_ready"] is False

    # An explicit retry that fails must also retire an earlier login token.
    receiver._ensure_authentication()
    receiver.get_item_metadata("movie")
    assert receiver._CATALOG_CACHE
    monkeypatch.setattr(
        receiver._urlrequest,
        "urlopen",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("login rejected")),
    )
    assert receiver.authenticate_once()["reason"] == "auth_failed"
    assert receiver.catalog_token() == ""
    assert receiver.session_token() == ""
    assert not receiver._CATALOG_CACHE
    assert receiver.status()["catalog_ready"] is False
    assert receiver.status()["control_auth_source"] == "api_key"
    assert receiver.control_token() == "cast-key"
    assert receiver.status()["sync_health"] == "ok"


def test_api_key_only_setup_remains_functional(shared_client, monkeypatch):
    monkeypatch.setattr(receiver, "_AUTH_USERNAME", "")
    monkeypatch.setattr(receiver, "_AUTH_PASSWORD", "")
    monkeypatch.setitem(receiver._STATUS, "auth_user_configured", False)
    receiver._ensure_authentication()
    assert shared_client == []
    assert receiver.catalog_token() == "cast-key"
    assert receiver._request_context().catalog_token == "cast-key"
    assert receiver.status()["catalog_auth_source"] == "api_key"
    assert receiver.status()["catalog_ready"] is True


def test_shared_cast_media_is_independent_of_concurrent_client_browsing(shared_client, monkeypatch):
    import threading

    receiver._ensure_authentication()
    entered = threading.Event()
    release = threading.Event()
    original_open = receiver._urlrequest.urlopen
    failures = []

    def urlopen(req, timeout=5):
        if req.get_header("X-emby-token") == "cast-key":
            entered.set()
            assert release.wait(5), "test did not release the cast lookup"
        return original_open(req, timeout=timeout)

    def sink(action, payload, *, guard=None):
        assert receiver.catalog_token() == "cast-key"
        return receiver.get_item_detail("movie", user_id_override=payload["ControllingUserId"])

    monkeypatch.setattr(receiver._urlrequest, "urlopen", urlopen)
    monkeypatch.setattr(receiver, "_COMMAND_SINK", sink)

    def cast():
        try:
            assert (
                receiver.dispatch_command("play", {"ControllingUserId": "viewer-id"})["title"]
                == "Movie"
            )
            assert receiver.catalog_token() == "client-token"
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=cast)
    thread.start()
    try:
        assert entered.wait(5), "cast lookup never reached HTTP"
        assert receiver.catalog_token() == "client-token"
        assert receiver.get_item_detail("movie")["title"] == "Movie"
        assert shared_client[-1].get_header("X-emby-token") == "client-token"
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert not failures
    assert shared_client[-1].get_header("X-emby-token") == "cast-key"
    assert 'DeviceId="tv-device"' in shared_client[-1].get_header("X-emby-authorization")
    # Cache hits in either role must retain that role's media/image credential.
    client_detail = receiver.get_item_detail("movie")
    cast_detail = receiver.dispatch_command("play", {"ControllingUserId": "viewer-id"})
    assert "client-token" in client_detail["thumbnail"]
    assert "cast-key" in cast_detail["thumbnail"]


def test_cast_credential_scope_is_reset_on_failure(shared_client, monkeypatch):
    receiver._ensure_authentication()

    def fail(*args, **kwargs):
        assert receiver.catalog_token() == "cast-key"
        raise RuntimeError("command failed")

    monkeypatch.setattr(receiver, "_COMMAND_SINK", fail)
    with pytest.raises(RuntimeError, match="command failed"):
        receiver.dispatch_command("play", {})
    assert receiver.catalog_token() == "client-token"
    assert receiver._request_context().catalog_token == "client-token"


def test_catalog_headers_carry_the_client_device_identity(monkeypatch) -> None:
    """Jellyfin reads Authorization first, so it must not be token-only.

    A token-only value authenticates but drops the DeviceId, which filed every
    catalog call under one anonymous session named after the server and made
    the ``-client`` device split invisible to Jellyfin.
    """
    monkeypatch.setattr(receiver, "_API_KEY", "shared-api-key")
    monkeypatch.setattr(receiver, "_ACCESS_TOKEN", "client-token")
    monkeypatch.setattr(receiver, "_AUTH_MODE", "shared_api_key")
    for key, value in (
        ("device_id", "relaytv-den"),
        ("device_name", "Living Room"),
        ("client_name", "RelayTV"),
        ("client_version", "1.0"),
    ):
        monkeypatch.setitem(receiver._STATUS, key, value)

    headers = receiver._build_emby_headers(token="client-token")

    assert headers["Authorization"] == headers["X-Emby-Authorization"]
    assert 'DeviceId="relaytv-den-client"' in headers["Authorization"]
    assert 'Token="client-token"' in headers["Authorization"]
    assert headers["X-Emby-Token"] == "client-token"

    cast = receiver._build_emby_headers(token="shared-api-key")

    assert 'DeviceId="relaytv-den"' in cast["Authorization"]


@pytest.mark.parametrize(
    "value",
    [
        "21fe4ebb571840af92e9862a8c432a34",
        "21fe4ebb-5718-40af-92e9-862a8c432a34",
        "21FE4EBB571840AF92E9862A8C432A34",
    ],
)
def test_server_user_ids_are_accepted_bare_or_dashed(value) -> None:
    assert receiver.is_server_user_id(value) is True


@pytest.mark.parametrize("value", ["mark", "", "   ", "not-a-guid", "21fe4ebb5718"])
def test_values_that_cannot_address_a_user_are_rejected(value) -> None:
    assert receiver.is_server_user_id(value) is False


def test_a_username_in_the_preferred_id_field_is_ignored_not_used(monkeypatch) -> None:
    """A username routes catalog reads to /Users/<name>/Items, which 400s.

    Falling back to the authenticated profile keeps user data working; the
    rejected text goes to status so the settings screen can explain itself.
    """
    monkeypatch.setattr(receiver, "_preferred_catalog_user_id", lambda: "mark")

    user_id, source, rejected = receiver._effective_catalog_user(
        {"auth_user_id": "21fe4ebb571840af92e9862a8c432a34"}
    )

    assert user_id == "21fe4ebb571840af92e9862a8c432a34"
    assert source == "authenticated"
    assert rejected == "mark"


def test_a_rejected_preferred_id_is_reported_even_without_a_login(monkeypatch) -> None:
    monkeypatch.setattr(receiver, "_preferred_catalog_user_id", lambda: "mark")

    user_id, source, rejected = receiver._effective_catalog_user({"auth_user_id": ""})

    assert (user_id, source, rejected) == ("", "none", "mark")


def test_a_real_preferred_id_still_wins_over_the_login(monkeypatch) -> None:
    monkeypatch.setattr(
        receiver, "_preferred_catalog_user_id", lambda: "aaaaaaaabbbbccccddddeeeeeeeeeeee"
    )

    user_id, source, rejected = receiver._effective_catalog_user(
        {"auth_user_id": "21fe4ebb571840af92e9862a8c432a34"}
    )

    assert user_id == "aaaaaaaabbbbccccddddeeeeeeeeeeee"
    assert source == "preferred"
    assert rejected == ""


def test_a_half_filled_login_is_not_reported_as_configured(monkeypatch) -> None:
    """A username with no password cannot sign in, so it is not a login.

    It must still withhold the administrator-level API key from catalog reads,
    which is what `auth_user_partial` carries.
    """
    for name, value in (
        ("_AUTH_USERNAME", "mark"),
        ("_AUTH_PASSWORD", ""),
        ("_AUTH_MODE", "shared_api_key"),
        ("_API_KEY", "shared-api-key"),
    ):
        monkeypatch.setattr(receiver, name, value)
    raw = {
        "enabled": True,
        "running": True,
        "connected": False,
        "server_url": "http://jf.example",
        "auth_mode": "shared_api_key",
        "api_key_configured": True,
        "authenticated": False,
        "auth_user_configured": False,
        "auth_user_partial": True,
        # Isolate the health verdict from the transport checks that run first.
        "last_progress_ok": True,
        "last_stopped_ok": True,
        "last_register_ok": True,
    }

    out = receiver._status_with_sync_health(raw)

    assert out["catalog_auth_source"] == "none"
    assert out["sync_health_reason"] == "client_login_incomplete"


def test_an_api_key_only_setup_still_browses_on_the_key() -> None:
    raw = {
        "enabled": True,
        "running": True,
        "connected": True,
        "server_url": "http://jf.example",
        "auth_mode": "shared_api_key",
        "api_key_configured": True,
        "authenticated": False,
        "auth_user_configured": False,
        "auth_user_partial": False,
    }

    assert receiver._status_with_sync_health(raw)["catalog_auth_source"] == "api_key"


def test_the_cast_scope_covers_the_dispatched_command(monkeypatch) -> None:
    seen: list[bool] = []
    monkeypatch.setattr(
        receiver,
        "_COMMAND_SINK",
        lambda action, payload, guard=None: seen.append(receiver.catalog_scope_is_cast()),
    )

    receiver.dispatch_command("play", {})

    assert seen == [True]
    # The scope is released, so a later browser request is not cast-scoped.
    assert receiver.catalog_scope_is_cast() is False


def test_binding_carries_the_cast_scope_onto_another_thread() -> None:
    """A ContextVar is not inherited by a thread, so cast work must bind it."""
    import threading

    unbound: list[bool] = []
    bound: list[bool] = []

    with receiver.cast_catalog_scope():
        assert receiver.catalog_scope_is_cast() is True
        wrapped = receiver.bind_catalog_scope(
            lambda: bound.append(receiver.catalog_scope_is_cast())
        )
        plain = threading.Thread(target=lambda: unbound.append(receiver.catalog_scope_is_cast()))
        carried = threading.Thread(target=wrapped)
        plain.start()
        carried.start()
        plain.join()
        carried.join()

    assert unbound == [False]
    assert bound == [True]


def test_request_context_allows_reconfigure_during_settings_read(monkeypatch):
    import threading

    entered, release, switched = threading.Event(), threading.Event(), threading.Event()
    results = []
    monkeypatch.setattr(receiver, "_CONFIG_GENERATION", 10)
    monkeypatch.setattr(receiver, "_STATUS", {"server_url": "http://old.test"})

    def settings():
        if not entered.is_set():
            entered.set()
            release.wait(5)
            return {"jellyfin_user_id": "a" * 32}
        return {"jellyfin_user_id": "b" * 32}

    def switch():
        with receiver._LOCK:
            receiver._CONFIG_GENERATION += 1
            receiver._STATUS["server_url"] = "http://new.test"
        switched.set()

    monkeypatch.setattr(state, "get_settings", settings)
    reader = threading.Thread(target=lambda: results.append(receiver._request_context()))
    writer = threading.Thread(target=switch)
    reader.start()
    try:
        assert entered.wait(2)
        writer.start()
        assert switched.wait(2), "settings read held the receiver lock"
    finally:
        release.set()
        reader.join(5)
        if writer.ident:
            writer.join(5)
    assert len(results) == 1
    context = results[0]
    assert (context.server_url, context.generation, context.catalog_user_id) == (
        "http://new.test", 11, "b" * 32,
    )


@pytest.mark.parametrize("fallback", [
    "", "wrong", "truncated", "missing_count", "unnumbered", "mismatched",
])
def test_adjacent_normalizes_only_neighbors_and_stops_on_valid_listing(monkeypatch, fallback):
    calls, thumbs = [], []
    monkeypatch.setattr(receiver, "_CATALOG_CACHE", {})
    monkeypatch.setattr(receiver, "_STATUS", {})
    monkeypatch.setattr(receiver, "_catalog_request_inputs", lambda: ("http://jf.test", "tok", "u", 1))
    monkeypatch.setattr(receiver, "get_item_detail", lambda *a, **kw: {
        "item_id": "2500", "type": "episode", "series_id": "s", "series_name": "Show",
        "season_number": 1, "episode_number": 2500,
    })
    monkeypatch.setattr(receiver, "attach_local_thumbnail", lambda item: thumbs.append(item["item_id"]))

    def get(url, **kw):
        calls.append(url)
        if fallback in {"truncated", "missing_count", "unnumbered", "mismatched"} and len(calls) == 1:
            rows = [
                {"Id": str(i), "Type": "Episode", "SeriesId": "s",
                 "ParentIndexNumber": 1, "IndexNumber": i}
                for i in (2499, 2500)
            ]
            if fallback == "missing_count":
                return {"Items": rows}
            if fallback == "unnumbered":
                rows.append({"Id": "2501", "Type": "Episode", "SeriesId": "s"})
            if fallback == "mismatched":
                rows.append({"Id": "other", "Type": "Episode", "SeriesId": "other",
                             "SeriesName": "Show", "ParentIndexNumber": 1, "IndexNumber": 2501})
            return {"TotalRecordCount": 5000 if fallback == "truncated" else len(rows), "Items": rows}
        if fallback == "wrong" and len(calls) == 1:
            return {"Items": [
                {"Id": "2500", "Type": "Movie"},
                {"Id": "2501", "Type": "Episode", "SeriesId": "wrong",
                 "IndexNumber": 2501, "ParentIndexNumber": 1},
            ]}
        if fallback and len(calls) == 2:
            return {"Items": []}
        return {"TotalRecordCount": 5000, "Items": [
            {"Id": str(i), "Type": "Episode", "SeriesId": "s", "SeriesName": "Show",
             "ParentIndexNumber": 1, "IndexNumber": i, "Name": f"Part {i}"}
            for i in range(5000, 0, -1)
        ]}

    monkeypatch.setattr(receiver, "_get_json", get)
    pair = receiver.get_adjacent_episodes("2500", refresh=True)
    assert pair["prev"]["item_id"] == "2499"
    assert pair["next"]["subtitle"] == "S01E2501 · Part 2501"
    assert thumbs == ["2499", "2501"]
    assert len(calls) == (3 if fallback else 1)
    assert ("/Users/u/Items?" if fallback else "/Shows/s/Episodes?UserId=u") in calls[-1]


def test_adjacent_finds_next_season_from_partial_listing(monkeypatch):
    monkeypatch.setattr(receiver, "_CATALOG_CACHE", {})
    monkeypatch.setattr(receiver, "_STATUS", {})
    monkeypatch.setattr(receiver, "_catalog_request_inputs", lambda: ("http://jf.test", "tok", "u", 1))
    monkeypatch.setattr(receiver, "get_item_detail", lambda *a, **kw: {
        "item_id": "e2", "type": "episode", "series_id": "s", "season_number": 1, "episode_number": 2,
    })
    thumbs = []
    monkeypatch.setattr(receiver, "attach_local_thumbnail", lambda item: thumbs.append(item["item_id"]))

    def get(url, **kw):
        if "/Seasons?" in url:
            return {"Items": [{"Id": "next", "IndexNumber": 2, "Type": "Season"}]}
        episodes = [(2, 1, "e3")] if "SeasonId=next" in url else [(1, 2, "e2"), (1, 1, "e1")]
        return {"Items": [
            {"Id": iid, "Type": "Episode", "SeriesId": "s",
             "ParentIndexNumber": season, "IndexNumber": episode}
            for season, episode, iid in episodes
        ]}

    monkeypatch.setattr(receiver, "_get_json", get)
    pair = receiver.get_adjacent_episodes("e2", refresh=True)
    assert pair["next"]["item_id"] == "e3"
    assert thumbs == ["e1", "e3"]


def test_detail_cache_scopes_resume_and_thumbnail_to_token(shared_client, monkeypatch):
    receiver._ensure_authentication()
    calls = []

    def get(url, *, token, **kw):
        calls.append(token)
        return {"Id": "film", "Type": "Movie", "Name": "Film",
                "UserData": {"PlaybackPositionTicks": len(calls) * 10_000_000}}

    monkeypatch.setattr(receiver, "_get_json", get)
    assert receiver.get_item_detail("film")["resume_pos"] == 1
    monkeypatch.setattr(receiver, "_ACCESS_TOKEN", "replacement")
    detail = receiver.get_item_detail("film")
    assert detail["resume_pos"] == 2 and "api_key=replacement" in detail["thumbnail"]
    assert receiver.get_item_detail("film") == detail
    assert calls == ["client-token", "replacement"]


def test_current_401_retires_catalog_before_reauth(shared_client):
    receiver._ensure_authentication()
    assert receiver.get_item_detail("movie")
    epoch = receiver.catalog_epoch()
    receiver._invalidate_session_auth_on_401(token_used="older")
    assert receiver.catalog_epoch() == epoch and receiver._CATALOG_CACHE
    receiver._invalidate_session_auth_on_401(token_used="client-token")
    assert receiver.catalog_epoch() > epoch
    assert not receiver._CATALOG_CACHE


@pytest.mark.parametrize("listing", ["get_item_detail", "list_movies", "list_series"])
def test_inflight_catalog_read_cannot_overwrite_refresh(shared_client, monkeypatch, listing):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    receiver._ensure_authentication()
    entered, release = threading.Event(), threading.Event()
    calls = []

    def get(url, **kw):
        calls.append(url)
        stale = len(calls) == 1
        if stale:
            entered.set()
            assert release.wait(5)
        row = {"Id": "item", "Name": "old" if stale else "new",
               "Type": "Series" if listing == "list_series" else "Movie"}
        return row if listing == "get_item_detail" else {"Items": [row], "TotalRecordCount": 1}

    def read(refresh=False):
        if listing == "get_item_detail":
            return receiver.get_item_detail("item", refresh=refresh)["title"]
        return getattr(receiver, listing)(refresh=refresh)["items"][0]["title"]

    monkeypatch.setattr(receiver, "_get_json", get)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(read)
        try:
            assert entered.wait(2)
            receiver._catalog_cache_clear()
            assert read(refresh=True) == "new"
        finally:
            release.set()
        assert future.result(timeout=5) == "old"
    assert read() == "new"
    assert len(calls) == 2
