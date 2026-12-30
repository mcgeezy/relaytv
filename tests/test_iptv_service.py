# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import pytest

from relaytv_app.config import runtime_config
from relaytv_app.integrations import iptv_service
from relaytv_app import player, state


PLAYLIST = """#EXTM3U
#EXTINF:-1 tvg-id="news.example" tvg-name="Example News" tvg-logo="https://img.example/logo.png" group-title="News",Example News
#EXTVLCOPT:http-user-agent=Example Agent
#EXTVLCOPT:http-referrer=https://ref.example/
https://catalog.example/list/streams/news.m3u8
#EXTINF:-1 group-title="Local",Local One
https://stream.example/local.m3u8
"""


@pytest.fixture
def iptv_tmp(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAYTV_IPTV_DB_PATH", str(tmp_path / "iptv.sqlite3"))
    monkeypatch.setenv("RELAYTV_IPTV_ENABLED", "1")
    runtime_config.refresh_from_env()
    iptv_service.reset_store_for_tests()
    yield
    iptv_service.reset_store_for_tests()


def test_parse_m3u_reads_metadata_headers_and_relative_urls(iptv_tmp) -> None:
    relative = PLAYLIST.replace(
        "https://catalog.example/list/streams/news.m3u8", "streams/news.m3u8"
    )
    items = iptv_service.parse_m3u(relative, base_url="https://catalog.example/list/main.m3u")

    assert len(items) == 2
    assert items[0] == {
        "name": "Example News",
        "tvg_id": "news.example",
        "tvg_name": "Example News",
        "logo_url": "https://img.example/logo.png",
        "group_title": "News",
        "user_agent": "Example Agent",
        "referrer": "https://ref.example/",
        "stream_url": "https://catalog.example/list/streams/news.m3u8",
        "upstream_index": 0,
    }


def test_parse_m3u_rejects_hls_manifest_as_catalog(iptv_tmp) -> None:
    manifest = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:1\nsegment.ts\n"

    with pytest.raises(ValueError, match="HLS media/master"):
        iptv_service.parse_m3u(manifest, base_url="https://stream.example/live.m3u8")


def test_refresh_preserves_favorite_hidden_and_rank_across_url_rotation(
    iptv_tmp, monkeypatch
) -> None:
    source = iptv_service.create_source(
        name="Test",
        content=PLAYLIST,
        refresh_interval_sec=3600,
    )
    first = iptv_service.refresh_source(str(source["id"]))
    assert first["active"] == 2

    catalog = iptv_service.list_channels(source_id=str(source["id"]))
    news = next(item for item in catalog["items"] if item["tvg_id"] == "news.example")
    iptv_service.update_channel(
        str(source["id"]), str(news["channel_id"]), {"favorite": True, "hidden": True}
    )

    rotated = PLAYLIST.replace("streams/news.m3u8", "streams/news-token-2.m3u8")
    raw_source = iptv_service.store().get_source(str(source["id"]))
    assert raw_source is not None
    monkeypatch.setattr(
        iptv_service,
        "_fetch_source",
        lambda _source: (rotated, "etag-2", "", False, ""),
    )
    second = iptv_service.refresh_source(str(source["id"]))

    assert second["inserted"] == 0
    updated = iptv_service.store().get_channel(
        str(source["id"]), str(news["channel_id"]), redacted=True
    )
    assert updated is not None
    assert updated["favorite"] is True
    assert updated["hidden"] is True


def test_source_and_channel_public_payloads_hide_credentials(iptv_tmp) -> None:
    source = iptv_service.create_source(
        name="Secret",
        location="https://user:pass@example.test/list.m3u?token=secret",
        refresh_interval_sec=3600,
    )
    public = iptv_service.store().get_source(str(source["id"]), redacted=True)

    assert public is not None
    assert public["location_host"] == "example.test"
    assert public["location_configured"] is True
    assert "location" not in public


def test_availability_requires_three_failures_and_recovers(iptv_tmp) -> None:
    source = iptv_service.create_source(name="Test", content=PLAYLIST)
    iptv_service.refresh_source(str(source["id"]))
    item = iptv_service.list_channels(source_id=str(source["id"]))["items"][0]
    channel_id = str(item["channel_id"])

    one = iptv_service.store().mark_channel_check(str(source["id"]), channel_id, available=False)
    two = iptv_service.store().mark_channel_check(str(source["id"]), channel_id, available=False)
    three = iptv_service.store().mark_channel_check(str(source["id"]), channel_id, available=False)
    recovered = iptv_service.store().mark_channel_check(
        str(source["id"]), channel_id, available=True
    )

    assert one and one["availability"] == "suspect"
    assert two and two["availability"] == "suspect"
    assert three and three["availability"] == "unavailable"
    assert recovered and recovered["availability"] == "available"
    assert recovered["consecutive_failures"] == 0


def test_directory_is_searchable_and_never_returns_playlist_locations(iptv_tmp) -> None:
    results = iptv_service.directory("news")

    assert [item["id"] for item in results] == ["iptv-org-news"]
    assert all("location" not in item for item in results)


def test_channel_action_uses_playback_service_and_marks_success(iptv_tmp, monkeypatch) -> None:
    source = iptv_service.create_source(name="Test", content=PLAYLIST)
    iptv_service.refresh_source(str(source["id"]))
    item = iptv_service.list_channels(source_id=str(source["id"]))["items"][0]
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        iptv_service.playback_service,
        "play_now",
        lambda media, **kwargs: (
            calls.append({"media": media, **kwargs}) or {"title": media["title"]}
        ),
    )

    result = iptv_service.channel_action(str(source["id"]), str(item["channel_id"]), "play_now")

    assert result["ok"] is True
    assert calls[0]["use_resolver"] is False
    assert calls[0]["media"]["provider"] == "iptv"
    assert calls[0]["media"]["http_headers"]["User-Agent"] == "Example Agent"


def test_iptv_queue_persistence_keeps_only_opaque_catalog_reference(iptv_tmp) -> None:
    persisted = state._persistable_queue_item(
        {
            "provider": "iptv",
            "title": "Private channel",
            "url": "https://stream.example/customer-secret/live.m3u8?token=secret",
            "http_headers": {"Referer": "https://private.example/customer-secret"},
            "iptv_source_id": "source-1",
            "iptv_channel_id": "channel-1",
        }
    )

    assert persisted is not None
    assert persisted["url"] == "https://iptv.invalid/source-1/channel-1"
    assert persisted["iptv_source_id"] == "source-1"
    assert persisted["iptv_channel_id"] == "channel-1"
    assert "http_headers" not in persisted
    assert "secret" not in str(persisted)


def test_mpv_iptv_header_args_are_supported_and_redacted(iptv_tmp, monkeypatch) -> None:
    monkeypatch.setattr(player.state, "get_settings", lambda: {"volume": 75})
    monkeypatch.setattr(player, "_effective_audio_device", lambda settings=None: "")
    monkeypatch.setattr(player, "_x11_mode_active", lambda selected_mode=None: False)
    monkeypatch.setattr(player, "_x11_overlay_enabled", lambda: False)
    monkeypatch.setattr(player, "_provider_hint_for_stream", lambda *_a, **_k: "iptv")
    monkeypatch.setattr(player, "_should_force_ytdl_off", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *_a, **_k: "")

    args = player._build_mpv_args(
        "https://stream.example/live.m3u8",
        None,
        "x11",
        http_headers={"User-Agent": "Private Agent", "Referer": "https://private.example/"},
    )

    assert "--user-agent=Private Agent" in args
    assert "--referrer=https://private.example/" in args
    rendered = player._redacted_mpv_args(args)
    assert "Private Agent" not in rendered
    assert "private.example" not in rendered


def test_scheduled_checks_are_limited_to_favorites(iptv_tmp, monkeypatch) -> None:
    source = iptv_service.create_source(name="Test", content=PLAYLIST)
    iptv_service.refresh_source(str(source["id"]))
    channels = iptv_service.list_channels(source_id=str(source["id"]))["items"]
    favorite = channels[0]
    iptv_service.update_channel(str(source["id"]), str(favorite["channel_id"]), {"favorite": True})
    checked: list[tuple[str, str]] = []
    monkeypatch.setattr(
        iptv_service,
        "check_channel",
        lambda source_id, channel_id: checked.append((source_id, channel_id)) or {},
    )

    iptv_service._check_due_favorites()

    assert checked == [(str(source["id"]), str(favorite["channel_id"]))]


def test_remove_unavailable_updates_source_channel_count(iptv_tmp) -> None:
    source = iptv_service.create_source(name="Test", content=PLAYLIST)
    sid = str(source["id"])
    iptv_service.refresh_source(sid)
    item = iptv_service.list_channels(source_id=sid)["items"][0]
    for _ in range(3):
        iptv_service.store().mark_channel_check(sid, str(item["channel_id"]), available=False)

    assert iptv_service.store().get_source(sid, redacted=True)["channel_count"] == 2
    removed = iptv_service.store().remove_unavailable(source_id=sid)
    assert removed == 1
    assert iptv_service.store().get_source(sid, redacted=True)["channel_count"] == 1


def test_scheduled_checks_skip_disabled_sources(iptv_tmp) -> None:
    source = iptv_service.create_source(name="Test", content=PLAYLIST)
    sid = str(source["id"])
    iptv_service.refresh_source(sid)
    item = iptv_service.list_channels(source_id=sid)["items"][0]
    iptv_service.update_channel(sid, str(item["channel_id"]), {"favorite": True})

    due = iptv_service.store().channels_due_for_check(before=9e18, limit=10)
    assert any(str(c["channel_id"]) == str(item["channel_id"]) for c in due)

    iptv_service.store().update_source(sid, {"enabled": 0})
    assert iptv_service.store().channels_due_for_check(before=9e18, limit=10) == []


def test_update_source_location_switches_pasted_source_to_url(iptv_tmp) -> None:
    source = iptv_service.create_source(name="Pasted", content=PLAYLIST)
    sid = str(source["id"])
    assert iptv_service.store().get_source(sid)["kind"] == "upload"

    iptv_service.update_source(sid, {"location": "https://example.test/list.m3u"})
    raw = iptv_service.store().get_source(sid)
    assert raw["kind"] == "url"
    assert raw["content"] == ""
    assert raw["location"] == "https://example.test/list.m3u"


def test_refresh_keeps_identity_when_duplicate_tvg_appears(iptv_tmp, monkeypatch) -> None:
    source = iptv_service.create_source(name="Test", content=PLAYLIST)
    sid = str(source["id"])
    iptv_service.refresh_source(sid)
    news = next(
        c
        for c in iptv_service.list_channels(source_id=sid)["items"]
        if c["tvg_id"] == "news.example"
    )
    original_id = str(news["channel_id"])
    iptv_service.update_channel(sid, original_id, {"favorite": True})

    dup_playlist = PLAYLIST + (
        '#EXTINF:-1 tvg-id="news.example" tvg-name="Example News Duplicate" '
        'group-title="News",Example News Duplicate\n'
        "https://catalog.example/list/streams/news-dup.m3u8\n"
    )
    monkeypatch.setattr(
        iptv_service, "_fetch_source", lambda _s: (dup_playlist, "e", "", False, "")
    )
    iptv_service.refresh_source(sid)

    # A duplicate tvg-id appearing must not detach the incumbent's user state.
    updated = iptv_service.store().get_channel(sid, original_id, redacted=True)
    assert updated is not None
    assert updated["active"] is True
    assert updated["favorite"] is True


def test_update_source_location_clears_conditional_validators(iptv_tmp, monkeypatch) -> None:
    source = iptv_service.create_source(name="URL", location="https://old.example/list.m3u")
    sid = str(source["id"])
    monkeypatch.setattr(
        iptv_service,
        "_fetch_source",
        lambda _s: (PLAYLIST, "etag-1", "Mon, 01 Jan 2026 00:00:00 GMT", False, ""),
    )
    iptv_service.refresh_source(sid)
    raw = iptv_service.store().get_source(sid)
    assert raw["etag"] == "etag-1"
    assert raw["last_modified"] == "Mon, 01 Jan 2026 00:00:00 GMT"

    iptv_service.update_source(sid, {"location": "https://new.example/list.m3u"})
    raw2 = iptv_service.store().get_source(sid)
    assert raw2["etag"] == ""
    assert raw2["last_modified"] == ""
    assert raw2["location"] == "https://new.example/list.m3u"


def test_fetch_target_ssrf_guard_blocks_private_hosts(iptv_tmp) -> None:
    for url in (
        "http://127.0.0.1/list.m3u",
        "http://169.254.169.254/latest/meta-data",
        "http://192.168.1.10/x.m3u",
        "http://[::1]/x.m3u",
    ):
        with pytest.raises(ValueError):
            iptv_service._assert_fetch_target_allowed(url)


def test_fetch_target_ssrf_guard_allows_public(iptv_tmp, monkeypatch) -> None:
    monkeypatch.setattr(
        iptv_service.socket,
        "getaddrinfo",
        lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))],
    )
    iptv_service._assert_fetch_target_allowed("https://example.com/list.m3u")


def test_fetch_target_ssrf_guard_bypassed_with_api_token(iptv_tmp, monkeypatch) -> None:
    from relaytv_app import api_auth

    monkeypatch.setattr(api_auth, "configured_api_token", lambda: "operator-secret")
    # A configured token gates writes to the operator, who may target private hosts.
    iptv_service._assert_fetch_target_allowed("http://127.0.0.1/list.m3u")


def test_refresh_deduplicates_identical_entries(iptv_tmp) -> None:
    dup = (
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="News",Same Channel\n'
        "https://stream.example/same.m3u8\n"
        '#EXTINF:-1 group-title="News",Same Channel\n'
        "https://stream.example/same.m3u8\n"
    )
    source = iptv_service.create_source(name="Dup", content=dup)
    sid = str(source["id"])
    result = iptv_service.refresh_source(sid)

    # Identical entries collapse to one channel so count matches the catalog.
    assert result["active"] == 1
    assert iptv_service.store().get_source(sid, redacted=True)["channel_count"] == 1
    assert iptv_service.list_channels(source_id=sid)["total"] == 1


def test_check_channel_does_not_probe_private_hosts(iptv_tmp, monkeypatch) -> None:
    m3u = "#EXTM3U\n#EXTINF:-1,Loopback\nhttp://127.0.0.1:9/live.m3u8\n"
    source = iptv_service.create_source(name="Local", content=m3u)
    sid = str(source["id"])
    iptv_service.refresh_source(sid)
    cid = str(iptv_service.list_channels(source_id=sid)["items"][0]["channel_id"])

    class Boom:
        def open(self, *a, **k):
            raise AssertionError("must not probe a private host")

    monkeypatch.setattr(iptv_service, "_FETCH_OPENER", Boom())
    result = iptv_service.check_channel(sid, cid)
    assert result["availability"] == "suspect"  # marked unavailable without probing


def test_refresh_keeps_identity_when_duplicate_tvg_removed(iptv_tmp, monkeypatch) -> None:
    dup = PLAYLIST + (
        '#EXTINF:-1 tvg-id="news.example" tvg-name="Example News Duplicate" '
        'group-title="News",Example News Duplicate\n'
        "https://catalog.example/list/streams/news-dup.m3u8\n"
    )
    source = iptv_service.create_source(name="Test", content=dup)
    sid = str(source["id"])
    iptv_service.refresh_source(sid)
    orig = next(
        c for c in iptv_service.list_channels(source_id=sid)["items"] if c["name"] == "Example News"
    )
    orig_id = str(orig["channel_id"])
    iptv_service.update_channel(sid, orig_id, {"favorite": True})

    # The duplicate disappears; news.example is unique again. The survivor must
    # keep its name: identity instead of upgrading to tvg: and detaching state.
    monkeypatch.setattr(iptv_service, "_fetch_source", lambda _s: (PLAYLIST, "e", "", False, ""))
    iptv_service.refresh_source(sid)
    updated = iptv_service.store().get_channel(sid, orig_id, redacted=True)
    assert updated is not None
    assert updated["active"] is True
    assert updated["favorite"] is True


def test_refresh_resolves_relative_urls_against_final_url(iptv_tmp, monkeypatch) -> None:
    source = iptv_service.create_source(name="Redir", location="https://start.example/list.m3u")
    sid = str(source["id"])
    rel = "#EXTM3U\n#EXTINF:-1,Rel\nstreams/ch.m3u8\n"
    monkeypatch.setattr(
        iptv_service,
        "_fetch_source",
        lambda _s: (rel, "", "", False, "https://cdn.example/final/list.m3u"),
    )
    iptv_service.refresh_source(sid)
    cid = str(iptv_service.list_channels(source_id=sid)["items"][0]["channel_id"])
    channel = iptv_service.store().get_channel(sid, cid)
    assert channel["stream_url"] == "https://cdn.example/final/streams/ch.m3u8"


def test_disabled_source_hidden_from_discover_but_kept_in_my_channels(iptv_tmp) -> None:
    source = iptv_service.create_source(name="Test", content=PLAYLIST)
    sid = str(source["id"])
    iptv_service.refresh_source(sid)
    cid = str(iptv_service.list_channels(source_id=sid)["items"][0]["channel_id"])
    iptv_service.update_channel(sid, cid, {"added": True})

    assert iptv_service.list_channels(visibility="visible")["total"] == 2

    iptv_service.store().update_source(sid, {"enabled": 0})

    # Discover (no added_only) drops the disabled source and its groups.
    discover = iptv_service.list_channels(visibility="visible")
    assert discover["total"] == 0
    assert discover["groups"] == []
    # My Channels keeps the added channel from the now-disabled source.
    mine = iptv_service.list_channels(added_only=True, visibility="all")
    assert mine["total"] == 1
    assert str(mine["items"][0]["channel_id"]) == cid


@pytest.mark.parametrize("quote", ['"', "'"])
def test_padded_m3u_attributes_preserve_group_filtering(iptv_tmp, quote):
    playlist = (
        "#EXTM3U\n"
        f"#EXTINF:-1 group-title={quote} News {quote} "
        f"tvg-id={quote} news.example {quote},News\n"
        "https://stream.example/news.m3u8\n"
    )
    source = iptv_service.create_source(name="Padded", content=playlist)
    iptv_service.refresh_source(str(source["id"]))

    catalog = iptv_service.list_channels(source_id=str(source["id"]), group="News")

    assert catalog["total"] == 1
    assert catalog["groups"] == ["News"]
    assert catalog["items"][0]["tvg_id"] == "news.example"


@pytest.mark.parametrize("rebound_ip", ["127.0.0.1", "192.168.1.10", "100.64.0.10"])
def test_fetch_source_blocks_connect_time_dns_rebinding_when_token_unset(
    iptv_tmp, monkeypatch, rebound_ip: str
) -> None:
    import socket
    from relaytv_app import url_boundary

    monkeypatch.delenv("RELAYTV_API_TOKEN", raising=False)
    runtime_config.refresh_from_env()
    url_boundary.clear_connection_pool()

    target_host = "iptv-rebind.attacker.invalid-tld"
    lookups: list[str] = []
    connect_targets: list[object] = []
    orig_getaddrinfo = socket.getaddrinfo

    def _rebind_getaddrinfo(host, port, *args, **kwargs):
        if host != target_host:
            return orig_getaddrinfo(host, port, *args, **kwargs)
        # First two lookups (_assert_fetch_target_allowed: has_forbidden_resolved_address +
        # _fetch_target_host_is_public) see a public IP; the third lookup (connect-time
        # _safe_create_connection) rebinds to private/loopback/CGNAT.
        ip = "93.184.216.34" if len(lookups) < 2 else rebound_ip
        lookups.append(ip)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port or 80))]

    monkeypatch.setattr(socket, "getaddrinfo", _rebind_getaddrinfo)
    monkeypatch.setattr(
        socket.socket,
        "connect",
        lambda self, addr: connect_targets.append(addr),
    )

    with pytest.raises(ValueError, match="playlist fetch failed"):
        iptv_service._fetch_source(
            {"kind": "url", "location": f"http://{target_host}/list.m3u"}
        )

    assert lookups == ["93.184.216.34", "93.184.216.34", rebound_ip]
    assert connect_targets == [], f"connect-time rebind to {rebound_ip} was not blocked"


def test_fetch_source_uses_private_opener_only_when_api_token_configured(
    iptv_tmp, monkeypatch
) -> None:
    import http.server
    import socket
    import threading
    from relaytv_app import url_boundary

    class _PlaylistHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = PLAYLIST.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PlaylistHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url_boundary.clear_connection_pool()
        monkeypatch.delenv("RELAYTV_API_TOKEN", raising=False)
        runtime_config.refresh_from_env()
        with pytest.raises(ValueError):
            iptv_service._fetch_source(
                {"kind": "url", "location": f"http://127.0.0.1:{port}/list.m3u"}
            )

        monkeypatch.setenv("RELAYTV_API_TOKEN", "operator-secret-token")
        runtime_config.refresh_from_env()
        text, _etag, _lm, not_modified, _final = iptv_service._fetch_source(
            {"kind": "url", "location": f"http://127.0.0.1:{port}/list.m3u"}
        )
        assert not_modified is False
        assert "Example News" in text

        # Even with RELAYTV_API_TOKEN configured, connect-time rebinding to link-local is blocked.
        url_boundary.clear_connection_pool()
        rebind_host = "token-rebind.attacker.invalid-tld"
        lookups: list[str] = []
        connects: list[object] = []
        orig_getaddrinfo = socket.getaddrinfo

        def _metadata_rebind(host, p, *args, **kwargs):
            if host != rebind_host:
                return orig_getaddrinfo(host, p, *args, **kwargs)
            ip = "192.168.1.50" if not lookups else "169.254.169.254"
            lookups.append(ip)
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, p or 80))]

        monkeypatch.setattr(socket, "getaddrinfo", _metadata_rebind)
        monkeypatch.setattr(socket.socket, "connect", lambda self, addr: connects.append(addr))
        with pytest.raises(ValueError, match="playlist fetch failed"):
            iptv_service._fetch_source(
                {"kind": "url", "location": f"http://{rebind_host}:{port}/list.m3u"}
            )
        assert connects == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_iptv_store_closes_connections_enables_wal_and_precreates_0600(tmp_path, monkeypatch):
    import os
    import sqlite3
    import stat

    from relaytv_app.integrations.iptv_store import CatalogPublishRetired, IptvStore

    db_path = tmp_path / "iptv.sqlite3"
    tracked: list[sqlite3.Connection] = []
    preexisting_mode_on_first_connect: list[int | None] = []
    real_connect = sqlite3.connect

    def _tracking_connect(path, *args, **kwargs):
        if str(path) == str(db_path) and not preexisting_mode_on_first_connect:
            preexisting_mode_on_first_connect.append(
                stat.S_IMODE(os.stat(db_path).st_mode) if db_path.exists() else None
            )
        conn = real_connect(path, *args, **kwargs)
        tracked.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", _tracking_connect)

    store = IptvStore(str(db_path))
    assert preexisting_mode_on_first_connect == [0o600]
    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600

    src = store.create_source(source_id="s1", name="Test", kind="upload", content="#EXTM3U\n")
    assert src["id"] == "s1"
    assert len(store.list_sources()) == 1
    assert store.get_source("s1") is not None
    store.update_source("s1", {"name": "Renamed"})
    store.replace_catalog(
        "s1",
        [
            {
                "channel_id": "c1",
                "identity_key": "k1",
                "name": "One",
                "stream_url": "https://stream.example/1.m3u8",
                "upstream_index": 0,
            }
        ],
    )
    assert store.query_channels(source_id="s1")["total"] == 1
    assert store.get_channel("s1", "c1") is not None
    store.update_channel("s1", "c1", {"favorite": True})

    # Verify exception/rollback path also closes its connection.
    with pytest.raises(CatalogPublishRetired):
        store.replace_catalog("s1", [], publish_guard=lambda: False)

    assert len(tracked) >= 9
    for conn in tracked:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")

    # Verify WAL journal mode is persisted on the database.
    check_conn = real_connect(str(db_path))
    try:
        journal_mode = str(check_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    finally:
        check_conn.close()
    assert journal_mode == "wal"


def test_parse_m3u_bounds_dns_lookups_and_enforces_deferred_hosts_on_use(
    iptv_tmp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INT-7: huge unique-subdomain playlists cannot stall parse_m3u with unbounded DNS."""
    import time
    from fastapi import HTTPException

    lookup_calls: list[str] = []

    def _fake_forbidden_resolved(hostname: object) -> bool:
        host = str(hostname or "").strip().lower().rstrip(".")
        lookup_calls.append(host)
        return host in {"rebind-after-budget.internal", "logo-rebind-after-budget.internal"}

    monkeypatch.setattr(
        iptv_service.url_boundary,
        "has_forbidden_resolved_address",
        _fake_forbidden_resolved,
    )

    budget = int(getattr(iptv_service, "_PARSE_DNS_MAX_LOOKUPS", 64))
    assert 1 <= budget <= 128

    lines = ["#EXTM3U"]
    for i in range(budget + 40):
        lines.append(
            f'#EXTINF:-1 tvg-id="ch{i}" tvg-logo="https://logo-{i}.example.test/i.png",Ch {i}'
        )
        lines.append(f"https://stream-{i}.example.test/live.m3u8")
    # After DNS budget is exhausted:
    # 1. Forbidden IP literals must STILL be rejected immediately at parse time.
    lines.append("#EXTINF:-1,Literal Metadata Blocked")
    lines.append("http://169.254.169.254/latest/meta-data/")
    # 2. A hostname resolving to a forbidden IP is deferred during parse, then blocked on use.
    lines.append(
        '#EXTINF:-1 tvg-id="rebind" tvg-logo="https://logo-rebind-after-budget.internal/x.png",Deferred Rebind'
    )
    lines.append("https://rebind-after-budget.internal/live.m3u8")
    # 3. A valid stream with a deferred forbidden logo must have its logo stripped on use.
    lines.append(
        '#EXTINF:-1 tvg-id="badlogo" tvg-logo="https://logo-rebind-after-budget.internal/x.png",Deferred Bad Logo'
    )
    lines.append("https://ok-after-budget.example.test/live.m3u8")

    playlist = "\n".join(lines) + "\n"
    entries = iptv_service.parse_m3u(playlist)

    assert len(lookup_calls) == budget, f"expected at most {budget} lookups, got {len(lookup_calls)}"
    names = [str(e["name"]) for e in entries]
    assert "Literal Metadata Blocked" not in names
    assert "Deferred Rebind" in names
    assert "Deferred Bad Logo" in names

    # Store and verify lazy enforcement at playback and channel-check time.
    source = iptv_service.create_source(name="Huge", content=playlist)
    sid = str(source["id"])
    lookup_calls.clear()
    iptv_service.refresh_source(sid)
    assert len(lookup_calls) == budget

    catalog = iptv_service.list_channels(source_id=sid, limit=budget + 100)["items"]
    rebind_ch = next(c for c in catalog if c["name"] == "Deferred Rebind")
    badlogo_ch = next(c for c in catalog if c["name"] == "Deferred Bad Logo")

    with pytest.raises(HTTPException) as play_exc:
        iptv_service.channel_action(sid, str(rebind_ch["channel_id"]), "play_now")
    assert play_exc.value.status_code == 400

    class _ForbidProbe:
        def open(self, *_a, **_kw):
            raise AssertionError("deferred forbidden host must never be probed")

    monkeypatch.setattr(iptv_service, "_FETCH_OPENER", _ForbidProbe())
    checked = iptv_service.check_channel(sid, str(rebind_ch["channel_id"]))
    assert checked["availability"] == "suspect"

    playable = iptv_service._playable_item(sid, str(badlogo_ch["channel_id"]))
    assert playable["thumbnail"] == ""

    # Time budget also caps slow synchronous DNS responses during parse_m3u.
    slow_calls: list[str] = []

    def _slow_dns(hostname: object) -> bool:
        slow_calls.append(str(hostname))
        time.sleep(0.05)
        return False

    monkeypatch.setattr(
        iptv_service.url_boundary, "has_forbidden_resolved_address", _slow_dns
    )
    monkeypatch.setattr(iptv_service, "_PARSE_DNS_TIME_BUDGET_SEC", 0.12)
    t0 = time.monotonic()
    slow_entries = iptv_service.parse_m3u(playlist)
    elapsed = time.monotonic() - t0
    assert len(slow_entries) == len(entries)
    assert 1 <= len(slow_calls) <= 6
    assert elapsed < 1.0


def test_refresh_discards_stale_catalog_and_worker_reschedules_new_url(
    iptv_tmp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-flight refresh for an old URL cannot populate a newly edited source."""
    import threading

    old_url = "https://old.example/list.m3u"
    new_url = "https://new.example/list.m3u"
    old_playlist = "#EXTM3U\n#EXTINF:-1,Old Channel\nhttps://stream.example/old.m3u8\n"
    new_playlist = "#EXTM3U\n#EXTINF:-1,New Channel\nhttps://stream.example/new.m3u8\n"

    source = iptv_service.create_source(name="Editable", location=old_url)
    sid = str(source["id"])

    old_started = threading.Event()
    release_old = threading.Event()
    new_finished = threading.Event()
    seen_fetches: list[tuple[str, str, str]] = []

    def _fetch(src: dict[str, object]) -> tuple[str, str, str, bool, str]:
        loc = str(src["location"])
        seen_fetches.append((loc, str(src.get("etag") or ""), str(src.get("last_modified") or "")))
        if loc == old_url:
            old_started.set()
            assert release_old.wait(5.0)
            return old_playlist, "old-etag", "Mon, 01 Jan 2026 00:00:00 GMT", False, old_url
        assert loc == new_url
        return new_playlist, "new-etag", "Tue, 02 Jan 2026 00:00:00 GMT", False, new_url

    original_replace = iptv_service.store().replace_catalog

    def _observed_replace(*args, **kwargs):
        result = original_replace(*args, **kwargs)
        if kwargs.get("etag") == "new-etag":
            new_finished.set()
        return result

    monkeypatch.setattr(iptv_service, "_fetch_source", _fetch)
    monkeypatch.setattr(iptv_service.store(), "replace_catalog", _observed_replace)

    iptv_service.start_worker()
    try:
        stale_results: list[dict[str, object]] = []
        t = threading.Thread(
            target=lambda: stale_results.append(iptv_service.refresh_source(sid)),
            daemon=True,
        )
        t.start()
        assert old_started.wait(5.0), "old refresh never started"

        try:
            iptv_service.update_source(sid, {"location": new_url})
            after_edit = iptv_service.store().get_source(sid)
            assert after_edit is not None
            assert after_edit["location"] == new_url
            assert after_edit["etag"] == ""
            assert after_edit["last_modified"] == ""
            assert after_edit["last_attempt_at"] is None
            assert after_edit["config_revision"] == 2
        finally:
            release_old.set()

        t.join(timeout=5.0)
        assert not t.is_alive()
        assert stale_results == [{"ok": False, "source_id": sid, "stale": True, "rescheduled": True}]

        assert new_finished.wait(5.0), "worker did not reschedule refresh for the new URL"
    finally:
        iptv_service.stop_worker()

    row = iptv_service.store().get_source(sid)
    assert row is not None
    assert row["location"] == new_url
    assert row["etag"] == "new-etag"
    assert row["last_modified"] == "Tue, 02 Jan 2026 00:00:00 GMT"
    assert row["channel_count"] == 1
    items = iptv_service.list_channels(source_id=sid, visibility="all")["items"]
    assert [item["name"] for item in items] == ["New Channel"]
    assert seen_fetches[0] == (old_url, "", "")
    assert (new_url, "", "") in seen_fetches


def test_refresh_discards_stale_not_modified_and_reschedules(
    iptv_tmp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-flight 304 for an old URL cannot record success/validators on an edited source."""
    import threading

    old_url = "https://old.example/list.m3u"
    new_url = "https://new.example/list.m3u"
    old_playlist = "#EXTM3U\n#EXTINF:-1,Old Channel\nhttps://stream.example/old.m3u8\n"
    new_playlist = "#EXTM3U\n#EXTINF:-1,New Channel\nhttps://stream.example/new.m3u8\n"

    source = iptv_service.create_source(name="Conditional", location=old_url)
    sid = str(source["id"])

    monkeypatch.setattr(
        iptv_service,
        "_fetch_source",
        lambda _s: (old_playlist, "etag-v1", "Mon, 01 Jan 2026 00:00:00 GMT", False, old_url),
    )
    iptv_service.refresh_source(sid)
    seeded = iptv_service.store().get_source(sid)
    assert seeded is not None
    seeded_success = seeded["last_success_at"]

    old_started = threading.Event()
    release_old = threading.Event()
    fetches: list[tuple[str, str, str]] = []

    def _fetch(src: dict[str, object]) -> tuple[str, str, str, bool, str]:
        loc = str(src["location"])
        fetches.append((loc, str(src.get("etag") or ""), str(src.get("last_modified") or "")))
        if loc == old_url:
            old_started.set()
            assert release_old.wait(5.0)
            return "", "etag-v1-304", "Mon, 01 Jan 2026 01:00:00 GMT", True, old_url
        return new_playlist, "etag-new", "Tue, 02 Jan 2026 00:00:00 GMT", False, new_url

    monkeypatch.setattr(iptv_service, "_fetch_source", _fetch)

    results: list[dict[str, object]] = []
    t = threading.Thread(
        target=lambda: results.append(iptv_service.refresh_source(sid)),
        daemon=True,
    )
    t.start()
    assert old_started.wait(5.0)
    try:
        iptv_service.update_source(sid, {"location": new_url})
    finally:
        release_old.set()
    t.join(timeout=5.0)
    assert not t.is_alive()

    assert results == [{"ok": False, "source_id": sid, "stale": True, "rescheduled": True}]
    mid = iptv_service.store().get_source(sid)
    assert mid is not None
    assert mid["location"] == new_url
    assert mid["etag"] == ""
    assert mid["last_modified"] == ""
    assert mid["last_success_at"] == seeded_success
    assert mid["last_attempt_at"] is None

    iptv_service._refresh_due_sources()
    final = iptv_service.store().get_source(sid)
    assert final is not None
    assert final["etag"] == "etag-new"
    assert final["last_modified"] == "Tue, 02 Jan 2026 00:00:00 GMT"
    assert [c["name"] for c in iptv_service.list_channels(source_id=sid)["items"]] == [
        "New Channel"
    ]
    assert fetches == [
        (old_url, "etag-v1", "Mon, 01 Jan 2026 00:00:00 GMT"),
        (new_url, "", ""),
    ]


def test_refresh_discards_stale_error_and_reschedules(
    iptv_tmp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing fetch for an old URL cannot record last_error or backoff on an edited source."""
    import threading

    old_url = "https://broken.example/list.m3u"
    new_url = "https://healthy.example/list.m3u"
    new_playlist = "#EXTM3U\n#EXTINF:-1,Healthy Channel\nhttps://stream.example/healthy.m3u8\n"

    source = iptv_service.create_source(name="ErrorRace", location=old_url)
    sid = str(source["id"])

    old_started = threading.Event()
    release_old = threading.Event()

    def _fetch(src: dict[str, object]) -> tuple[str, str, str, bool, str]:
        loc = str(src["location"])
        if loc == old_url:
            old_started.set()
            assert release_old.wait(5.0)
            raise ValueError("playlist fetch failed with HTTP 500")
        return new_playlist, "healthy-etag", "", False, new_url

    monkeypatch.setattr(iptv_service, "_fetch_source", _fetch)

    results: list[dict[str, object]] = []
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            results.append(iptv_service.refresh_source(sid))
        except BaseException as exc:  # pragma: no cover - regression assertion below
            errors.append(exc)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    assert old_started.wait(5.0)
    try:
        iptv_service.update_source(sid, {"location": new_url})
    finally:
        release_old.set()
    t.join(timeout=5.0)
    assert not t.is_alive()

    assert errors == []
    assert results == [{"ok": False, "source_id": sid, "stale": True, "rescheduled": True}]
    mid = iptv_service.store().get_source(sid)
    assert mid is not None
    assert mid["location"] == new_url
    assert mid["last_error"] == ""
    assert mid["last_attempt_at"] is None

    iptv_service._refresh_due_sources()
    final = iptv_service.store().get_source(sid)
    assert final is not None
    assert final["last_error"] == ""
    assert final["etag"] == "healthy-etag"
    assert final["channel_count"] == 1


def test_refresh_stale_disable_and_delete_do_not_reschedule_while_rename_succeeds(
    iptv_tmp, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    playlist = "#EXTM3U\n#EXTINF:-1,Chan\nhttps://stream.example/ch.m3u8\n"

    # 1. Disabling mid-refresh discards publish and does not reschedule.
    s_dis = iptv_service.create_source(name="ToDisable", location="https://a.example/list.m3u")
    sid_dis = str(s_dis["id"])
    entered, release = threading.Event(), threading.Event()

    def _blocking_fetch(src: dict[str, object]):
        entered.set()
        assert release.wait(5.0)
        return playlist, "e1", "", False, str(src["location"])

    monkeypatch.setattr(iptv_service, "_fetch_source", _blocking_fetch)
    res: list[dict[str, object]] = []
    t = threading.Thread(target=lambda: res.append(iptv_service.refresh_source(sid_dis)))
    t.start()
    assert entered.wait(5.0)
    try:
        iptv_service.update_source(sid_dis, {"enabled": False})
    finally:
        release.set()
    t.join(timeout=5.0)
    assert res == [{"ok": False, "source_id": sid_dis, "stale": True, "rescheduled": False}]
    row_dis = iptv_service.store().get_source(sid_dis)
    assert row_dis is not None
    assert row_dis["channel_count"] == 0
    assert row_dis["etag"] == ""

    # 2. Deleting mid-refresh discards publish cleanly without raising 502 or rescheduling.
    s_del = iptv_service.create_source(name="ToDelete", location="https://b.example/list.m3u")
    sid_del = str(s_del["id"])
    entered.clear()
    release.clear()
    res.clear()
    t = threading.Thread(target=lambda: res.append(iptv_service.refresh_source(sid_del)))
    t.start()
    assert entered.wait(5.0)
    try:
        iptv_service.delete_source(sid_del)
    finally:
        release.set()
    t.join(timeout=5.0)
    assert res == [{"ok": False, "source_id": sid_del, "stale": True, "rescheduled": False}]
    assert iptv_service.store().get_source(sid_del) is None

    # 3. Renaming mid-refresh does not bump config_revision and completes normally.
    s_ren = iptv_service.create_source(name="Before", location="https://c.example/list.m3u")
    sid_ren = str(s_ren["id"])
    entered.clear()
    release.clear()
    res.clear()
    t = threading.Thread(target=lambda: res.append(iptv_service.refresh_source(sid_ren)))
    t.start()
    assert entered.wait(5.0)
    try:
        iptv_service.update_source(sid_ren, {"name": "After"})
    finally:
        release.set()
    t.join(timeout=5.0)
    assert res[0]["ok"] is True
    assert res[0]["active"] == 1
    row_ren = iptv_service.store().get_source(sid_ren)
    assert row_ren is not None
    assert row_ren["name"] == "After"
    assert row_ren["etag"] == "e1"
    assert row_ren["channel_count"] == 1


def test_iptv_store_revision_guards_and_legacy_schema_migration(tmp_path) -> None:
    import sqlite3

    from relaytv_app.integrations.iptv_store import (
        CatalogPublishRetired,
        IptvStore,
        SourceRevisionMismatch,
    )

    # Create a legacy iptv_sources table without config_revision and verify migration.
    db_path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE iptv_schema (version INTEGER NOT NULL);
            INSERT INTO iptv_schema(version) VALUES (1);
            CREATE TABLE iptv_sources (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'url',
                location TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                preset_id TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                refresh_interval_sec INTEGER NOT NULL DEFAULT 21600,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_attempt_at REAL,
                last_success_at REAL,
                etag TEXT NOT NULL DEFAULT '',
                last_modified TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                channel_count INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO iptv_sources(id, name, kind, location, created_at, updated_at)
            VALUES ('legacy-1', 'Legacy', 'url', 'https://old.example/a.m3u', 1.0, 1.0);
            """
        )
        conn.commit()
    finally:
        conn.close()

    store = IptvStore(str(db_path))
    row = store.get_source("legacy-1")
    assert row is not None
    assert row["config_revision"] == 1
    assert "config_revision" not in store.get_source("legacy-1", redacted=True)

    # Bump revision via location edit.
    store.update_source("legacy-1", {"location": "https://new.example/b.m3u", "etag": ""})
    row2 = store.get_source("legacy-1")
    assert row2 is not None
    assert row2["config_revision"] == 2

    # Every write method rejects obsolete revision 1 atomically.
    with pytest.raises(SourceRevisionMismatch):
        store.mark_refresh_attempt("legacy-1", expected_revision=1)
    with pytest.raises(SourceRevisionMismatch):
        store.mark_refresh_not_modified(
            "legacy-1",
            etag="stale-etag",
            last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
            expected_revision=1,
        )
    with pytest.raises(SourceRevisionMismatch):
        store.mark_refresh_error("legacy-1", "stale error", expected_revision=1)
    with pytest.raises(SourceRevisionMismatch):
        store.replace_catalog(
            "legacy-1",
            [
                {
                    "channel_id": "ch1",
                    "identity_key": "k1",
                    "name": "Stale",
                    "stream_url": "https://stream.example/stale.m3u8",
                    "upstream_index": 0,
                }
            ],
            etag="stale-etag",
            last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
            expected_revision=1,
        )

    after_rejected = store.get_source("legacy-1")
    assert after_rejected is not None
    assert after_rejected["last_attempt_at"] is None
    assert after_rejected["last_success_at"] is None
    assert after_rejected["etag"] == ""
    assert after_rejected["last_modified"] == ""
    assert after_rejected["last_error"] == ""
    assert after_rejected["channel_count"] == 0
    assert store.query_channels(source_id="legacy-1", visibility="all")["total"] == 0

    # publish_guard retirement is also enforced inside mark_refresh_not_modified and mark_refresh_error.
    with pytest.raises(CatalogPublishRetired):
        store.mark_refresh_not_modified(
            "legacy-1",
            etag="retired-etag",
            expected_revision=2,
            publish_guard=lambda: False,
        )
    with pytest.raises(CatalogPublishRetired):
        store.mark_refresh_error(
            "legacy-1",
            "retired error",
            expected_revision=2,
            publish_guard=lambda: False,
        )
    after_retired = store.get_source("legacy-1")
    assert after_retired is not None
    assert after_retired["etag"] == ""
    assert after_retired["last_error"] == ""

    # Valid matching revision 2 succeeds on mark_refresh_not_modified.
    store.mark_refresh_not_modified(
        "legacy-1",
        etag="etag-2",
        last_modified="Wed, 03 Jan 2026 00:00:00 GMT",
        expected_revision=2,
    )
    after_304 = store.get_source("legacy-1")
    assert after_304 is not None
    assert after_304["etag"] == "etag-2"
    assert after_304["last_modified"] == "Wed, 03 Jan 2026 00:00:00 GMT"
    assert after_304["last_success_at"] is not None
    assert after_304["last_error"] == ""


def test_refresh_reschedules_after_worker_lock_contention_during_url_edit(
    iptv_tmp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the worker wakes up and hits 409 while the stale refresh still holds source_lock,
    releasing the stale refresh must re-wake the worker and refresh the new URL."""
    import threading
    from fastapi import HTTPException

    old_url = "https://old-busy.example/list.m3u"
    new_url = "https://new-busy.example/list.m3u"
    old_playlist = "#EXTM3U\n#EXTINF:-1,Old Busy\nhttps://stream.example/old.m3u8\n"
    new_playlist = "#EXTM3U\n#EXTINF:-1,New Busy\nhttps://stream.example/new.m3u8\n"

    source = iptv_service.create_source(name="Busy", location=old_url)
    sid = str(source["id"])

    old_in_fetch = threading.Event()
    worker_hit_409 = threading.Event()
    release_old = threading.Event()
    new_published = threading.Event()

    def _fetch(src: dict[str, object]) -> tuple[str, str, str, bool, str]:
        loc = str(src["location"])
        if loc == old_url:
            old_in_fetch.set()
            assert release_old.wait(5.0)
            return old_playlist, "old-etag", "", False, old_url
        assert loc == new_url
        return new_playlist, "new-etag", "", False, new_url

    real_refresh = iptv_service.refresh_source

    def _observed_refresh(source_id: str, **kwargs):
        try:
            result = real_refresh(source_id, **kwargs)
        except HTTPException as exc:
            if exc.status_code == 409 and "already running" in str(exc.detail):
                worker_hit_409.set()
            raise
        if result.get("ok") and not result.get("not_modified"):
            new_published.set()
        return result

    monkeypatch.setattr(iptv_service, "_fetch_source", _fetch)
    monkeypatch.setattr(iptv_service, "refresh_source", _observed_refresh)

    iptv_service.start_worker()
    try:
        stale_results: list[dict[str, object]] = []
        t = threading.Thread(
            target=lambda: stale_results.append(real_refresh(sid)),
            daemon=True,
        )
        t.start()
        assert old_in_fetch.wait(5.0)
        try:
            iptv_service.update_source(sid, {"location": new_url})
            # Wait until the worker genuinely collided with the in-flight refresh's lock.
            assert worker_hit_409.wait(5.0), "worker did not observe 409 contention"
        finally:
            release_old.set()

        t.join(timeout=5.0)
        assert not t.is_alive()
        assert stale_results == [{"ok": False, "source_id": sid, "stale": True, "rescheduled": True}]
        assert new_published.wait(5.0), "worker was not re-woken after stale refresh unlocked"
    finally:
        iptv_service.stop_worker()

    row = iptv_service.store().get_source(sid)
    assert row is not None
    assert row["location"] == new_url
    assert row["etag"] == "new-etag"
    assert [c["name"] for c in iptv_service.list_channels(source_id=sid)["items"]] == ["New Busy"]


def test_parse_m3u_caches_only_within_playlist_and_keeps_url_checks(iptv_tmp, monkeypatch):
    forbidden = set()
    monkeypatch.setattr(iptv_service.url_boundary, "has_forbidden_resolved_address", forbidden.__contains__)
    literal = iptv_service.url_boundary.is_forbidden_ip_literal
    checked = []

    def check(host):
        checked.append(host)
        return literal(host)

    monkeypatch.setattr(iptv_service.url_boundary, "is_forbidden_ip_literal", check)
    text = (
        '\ufeff#EXTM3U\r\n#EXTINF:-1 tvg-logo="https://img.test/a?token=private" group-title="A,B",One'
        '\rhttps://media.test/one\u2028#EXTINF:-1 tvg-logo="https://img.test/a?token=private",Two'
        '\nhttps://media.test/two\n#EXTINF:-1,Invalid port\nhttps://media.test:99999/three'
        '\n#EXTINF:-1,Forbidden\nhttp://169.254.169.254/\n'
        '#EXTINF:-1 tvg-logo="https://user:secret@img.test/a",Local\nhttp://127.0.0.1/live'
    )
    rows = iptv_service.parse_m3u(text)
    assert [row["name"] for row in rows] == ["One", "Two", "Local"]
    assert rows[0]["group_title"] == "A,B"
    assert [row["logo_url"] for row in rows] == ["https://img.test/a", "https://img.test/a", ""]
    assert checked.count("media.test") == checked.count("img.test") == 1
    forbidden.add("img.test")
    assert iptv_service.parse_m3u(text)[0]["logo_url"] == ""
    forbidden.add("media.test")
    assert [row["name"] for row in iptv_service.parse_m3u(text)] == ["Local"]


@pytest.mark.parametrize("tvg,identity", [("News", "tvg:news"), ("", "name:station one|local")])
def test_exact_duplicates_use_single_entry_identity(tvg, identity):
    first = {"name": "Station One", "group_title": "Local", "tvg_id": tvg,
             "stream_url": "https://stream.example/live", "upstream_index": 1}
    duplicate = dict(first, name="STATION  one", group_title=" local ", tvg_id=tvg.upper(),
                     stream_url=first["stream_url"] + " ", upstream_index=2)
    single, = iptv_service._assign_channel_ids("s", [first])
    combined, = iptv_service._assign_channel_ids("s", [first, duplicate])
    assert combined == single
    assert combined["identity_key"] == identity
    other = dict(duplicate, stream_url="https://stream.example/other")
    assert len(iptv_service._assign_channel_ids("s", [first, duplicate, other])) == 2


def test_legacy_url_identity_survives_duplicate_collapse(iptv_tmp):
    import hashlib

    content = '#EXTM3U\n#EXTINF:-1 tvg-id="news",Station\nhttps://stream.example/live\n'
    sid = str(iptv_service.create_source(name="News", content=content)["id"])
    entry, = iptv_service.parse_m3u(content)
    # Previous versions assigned url: keys when exact duplicates inflated both counts.
    key = "url:station||https://stream.example/live"
    cid = hashlib.sha256(f"{sid}|{key}".encode()).hexdigest()[:24]
    store = iptv_service.store()
    store.replace_catalog(sid, [dict(entry, channel_id=cid, identity_key=key)])
    store.update_channel(sid, cid, {"added": True, "favorite": True})
    iptv_service.refresh_source(sid)
    row = store.get_channel(sid, cid)
    assert row["active"] and row["added"] and row["favorite"]
    assert store.get_source(sid)["channel_count"] == 1


@pytest.mark.parametrize("tvg", ["news", ""], ids=["tvg", "name"])
def test_inactive_url_cannot_displace_active_favorite(iptv_tmp, tvg):
    import hashlib

    content = (
        f'#EXTM3U\n#EXTINF:-1 tvg-id="{tvg}" group-title="Local",Station\n'
        "https://stream.example/live\n"
    )
    sid = str(iptv_service.create_source(name="Local", content=content)["id"])
    entry, = iptv_service.parse_m3u(content)
    store = iptv_service.store()

    # Before the upgrade, duplicate lines produced a url: row. Removing the
    # duplicate created a new tvg: or name: row that the user then favorited.
    url_key = "url:station|local|https://stream.example/live"
    url_id = hashlib.sha256(f"{sid}|{url_key}".encode()).hexdigest()[:24]
    store.replace_catalog(sid, [dict(entry, channel_id=url_id, identity_key=url_key)])
    current, = iptv_service._assign_channel_ids(sid, [entry])
    assert current["identity_key"] == ("tvg:news" if tvg else "name:station|local")
    store.replace_catalog(sid, [current])
    cid = current["channel_id"]
    store.update_channel(sid, cid, {"added": True, "favorite": True})

    iptv_service.refresh_source(sid)
    row = store.get_channel(sid, cid)
    assert row["active"] and row["added"] and row["favorite"]
    assert not store.get_channel(sid, url_id)["active"]


def test_legacy_url_without_active_flag_is_treated_as_active():
    entry = {"tvg_id": "news", "name": "Station", "stream_url": "https://stream.example/live"}
    url_key = "url:station||https://stream.example/live"
    existing = [{"identity_key": "tvg:news", "active": True}, {"identity_key": url_key}]
    channel, = iptv_service._assign_channel_ids("s", [entry], existing)
    assert channel["identity_key"] == url_key


def test_inactive_url_is_reused_when_channel_returns_without_an_active_match():
    entry = {"tvg_id": "news", "name": "Station", "stream_url": "https://stream.example/live"}
    url_key = "url:station||https://stream.example/live"
    existing = [{"identity_key": url_key, "active": False}]
    channel, = iptv_service._assign_channel_ids("s", [entry], existing)
    assert channel["identity_key"] == url_key
