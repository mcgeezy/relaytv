# SPDX-License-Identifier: GPL-3.0-only
"""Tests for unified provider capability metadata and media URL classification."""

from __future__ import annotations

import ast
from pathlib import Path
import sys

import pytest

from relaytv_app import media_identity, peers, player, public_media, resolver
from relaytv_app.integrations import jellyfin_receiver


REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app" / "relaytv_app"


def test_provider_specs_capability_matrix_is_pinned() -> None:
    expected = {
        "youtube": media_identity.ProviderSpec(
            name="youtube",
            display_name="YouTube",
            domains=("youtube.com", "youtu.be", "youtube-nocookie.com", "youtubekids.com"),
            cdn_stream_domains=("googlevideo.com",),
            uses_ytdlp=True,
            default_queue_prefetch=True,
            force_stream_resolve=False,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "rumble": media_identity.ProviderSpec(
            name="rumble",
            display_name="Rumble",
            domains=("rumble.com",),
            cdn_stream_domains=(),
            uses_ytdlp=True,
            default_queue_prefetch=True,
            force_stream_resolve=True,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "twitch": media_identity.ProviderSpec(
            name="twitch",
            display_name="Twitch",
            domains=("twitch.tv",),
            cdn_stream_domains=(),
            uses_ytdlp=True,
            default_queue_prefetch=True,
            force_stream_resolve=False,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "tiktok": media_identity.ProviderSpec(
            name="tiktok",
            display_name="TikTok",
            domains=("tiktok.com",),
            cdn_stream_domains=(
                "tiktokcdn.com",
                "tiktokcdn-us.com",
                "tiktokcdn-eu.com",
                "byteoversea.com",
                "byteimg.com",
                "ibyteimg.com",
                "ibytedtos.com",
                "tiktokv.com",
                "tiktokv.us",
                "tiktokv.eu",
                "muscdn.com",
            ),
            uses_ytdlp=True,
            default_queue_prefetch=True,
            force_stream_resolve=False,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "bitchute": media_identity.ProviderSpec(
            name="bitchute",
            display_name="BitChute",
            domains=("bitchute.com",),
            cdn_stream_domains=(),
            uses_ytdlp=True,
            default_queue_prefetch=True,
            force_stream_resolve=True,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "odysee": media_identity.ProviderSpec(
            name="odysee",
            display_name="Odysee",
            domains=("odysee.com", "lbry.tv"),
            cdn_stream_domains=(),
            uses_ytdlp=True,
            default_queue_prefetch=True,
            force_stream_resolve=False,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "vimeo": media_identity.ProviderSpec(
            name="vimeo",
            display_name="Vimeo",
            domains=("vimeo.com",),
            cdn_stream_domains=(),
            uses_ytdlp=True,
            default_queue_prefetch=True,
            force_stream_resolve=False,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "rtsp": media_identity.ProviderSpec(
            name="rtsp",
            display_name="RTSP",
            domains=(),
            cdn_stream_domains=(),
            uses_ytdlp=False,
            default_queue_prefetch=False,
            force_stream_resolve=False,
            supports_mpv_up_next=False,
            live_kind="continuous_feed",
            allows_start_pos=False,
            peer_transfer_policy="credential_gated_url",
        ),
        "iptv": media_identity.ProviderSpec(
            name="iptv",
            display_name="IPTV",
            domains=(),
            cdn_stream_domains=(),
            uses_ytdlp=False,
            default_queue_prefetch=False,
            force_stream_resolve=False,
            supports_mpv_up_next=False,
            live_kind="continuous_feed",
            allows_start_pos=False,
            peer_transfer_policy="forbidden",
        ),
        "jellyfin": media_identity.ProviderSpec(
            name="jellyfin",
            display_name="Jellyfin",
            domains=(),
            cdn_stream_domains=(),
            uses_ytdlp=False,
            default_queue_prefetch=False,
            force_stream_resolve=False,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "emby": media_identity.ProviderSpec(
            name="emby",
            display_name="Emby",
            domains=(),
            cdn_stream_domains=(),
            uses_ytdlp=False,
            default_queue_prefetch=False,
            force_stream_resolve=False,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "plex": media_identity.ProviderSpec(
            name="plex",
            display_name="Plex",
            domains=(),
            cdn_stream_domains=(),
            uses_ytdlp=False,
            default_queue_prefetch=False,
            force_stream_resolve=False,
            supports_mpv_up_next=False,
            live_kind="none",
            allows_start_pos=True,
            peer_transfer_policy="forbidden",
        ),
        "upload": media_identity.ProviderSpec(
            name="upload",
            display_name="Upload",
            domains=(),
            cdn_stream_domains=(),
            uses_ytdlp=False,
            default_queue_prefetch=False,
            force_stream_resolve=False,
            supports_mpv_up_next=True,
            live_kind="none",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
        "other": media_identity.ProviderSpec(
            name="other",
            display_name="Other",
            domains=(),
            cdn_stream_domains=(),
            uses_ytdlp=True,
            default_queue_prefetch=False,
            force_stream_resolve=False,
            supports_mpv_up_next=True,
            live_kind="url_or_metadata",
            allows_start_pos=True,
            peer_transfer_policy="url",
        ),
    }

    assert media_identity.PROVIDER_SPECS == expected
    assert media_identity.default_queue_prefetch_providers() == frozenset(
        {"youtube", "rumble", "twitch", "tiktok", "bitchute", "odysee", "vimeo"}
    )
    assert media_identity.default_force_resolve_providers() == frozenset({"rumble", "bitchute"})


def test_sentinel_builders_and_detection() -> None:
    iptv_url = media_identity.build_iptv_sentinel_url("src-main", "ch-42")
    assert iptv_url == "https://iptv.invalid/src-main/ch-42"
    assert media_identity.build_iptv_sentinel_url("", "") == "https://iptv.invalid/channel"
    assert media_identity.is_sentinel_media_url(iptv_url) == "iptv"

    plex_url = media_identity.build_plex_sentinel_url()
    assert plex_url == "https://plex.invalid/item"
    assert media_identity.is_sentinel_media_url(plex_url) == "plex"

    jf_url = media_identity.build_jellyfin_sentinel_url("jf-42")
    assert jf_url == "https://jellyfin.invalid/item/jf-42"
    assert media_identity.is_sentinel_media_url(jf_url) == "jellyfin"
    assert media_identity.parse_jellyfin_sentinel_url(jf_url) == {
        "item_id": "jf-42",
        "server_id": "",
        "media_source_id": "",
    }
    jf_srv_url = media_identity.build_jellyfin_sentinel_url(
        "jf-42",
        server_id="srv-home",
        media_source_id="src-7",
    )
    assert jf_srv_url == "https://jellyfin.invalid/srv-home/jf-42?mediaSourceId=src-7"
    assert media_identity.is_sentinel_media_url(jf_srv_url) == "jellyfin"
    assert media_identity.parse_jellyfin_sentinel_url(jf_srv_url) == {
        "item_id": "jf-42",
        "server_id": "srv-home",
        "media_source_id": "src-7",
    }
    assert media_identity.build_jellyfin_sentinel_url("") == "https://jellyfin.invalid/item"
    assert media_identity.parse_jellyfin_sentinel_url("https://jellyfin.invalid/item") == {
        "item_id": "",
        "server_id": "",
        "media_source_id": "",
    }
    assert media_identity.parse_jellyfin_sentinel_url("https://example.com/item/jf-42") is None

    assert media_identity.is_sentinel_media_url("rtsp://plex.invalid/item") is None
    assert media_identity.is_sentinel_media_url("https://sub.plex.invalid/item") is None
    assert media_identity.is_sentinel_media_url("https://example.com/item") is None

    assert media_identity.classify_provider(iptv_url) == "iptv"
    assert media_identity.classify_provider(plex_url) == "plex"
    assert media_identity.classify_provider(jf_url) == "jellyfin"
    assert peers.wire_item({"url": plex_url, "title": "Opaque Plex"}) is None
    assert peers.wire_item({"url": jf_url, "title": "Opaque Jellyfin"}) is None


@pytest.mark.parametrize(
    "cdn_url,expected_provider",
    [
        ("https://v16m.tiktokcdn.com/abc/video.mp4?sig=1", "tiktok"),
        ("https://v16m-default.tiktokcdn-us.com/video/tos/stream.mp4?token=abc", "tiktok"),
        ("https://sf16-ies-music-va.byteoversea.com/obj/clip.mp4", "tiktok"),
        ("https://p16-sign-va.ibyteimg.com/tos/clip.mp4", "tiktok"),
        ("https://v16.tiktokv.com/aweme/v1/play/?expire=123", "tiktok"),
        ("https://v16.muscdn.com/video.mp4", "tiktok"),
        ("https://rr1---sn-ab5l6nzy.googlevideo.com/videoplayback?expire=1", "youtube"),
    ],
)
def test_cdn_stream_host_classification_requires_opt_in(
    cdn_url: str, expected_provider: str
) -> None:
    assert media_identity.classify_provider(cdn_url, include_cdn_hosts=False) == "other"
    assert resolver.provider_from_url(cdn_url) == "other"
    assert media_identity.classify_provider(cdn_url, include_cdn_hosts=True) == expected_provider
    assert player._provider_hint_for_stream(cdn_url, fallback_now_playing=False) == expected_provider


@pytest.mark.parametrize(
    "lookalike_url",
    [
        "https://evil-tiktokcdn.example/video.mp4?sig=123",
        "https://tiktokcdn.com.evil.example/video.mp4?token=abc",
        "https://not-tiktokcdn-us.com/stream.m3u8?expires=999",
        "https://byteoversea.evil.test/video.mp4?auth=1",
        "https://evilbyteimg.com/video.mp4?signature=1",
        "https://muscdn-mirror.example/video.mp4?sig=1",
        "https://evilgooglevideo.com/videoplayback?expire=1",
        "https://googlevideo.com.attacker.example/videoplayback?sig=1",
    ],
)
def test_lookalike_cdn_domains_never_classify_as_tiktok_or_youtube(lookalike_url: str) -> None:
    assert media_identity.classify_provider(lookalike_url, include_cdn_hosts=False) == "other"
    assert media_identity.classify_provider(lookalike_url, include_cdn_hosts=True) == "other"
    assert player._provider_hint_for_stream(lookalike_url, fallback_now_playing=False) == "other"
    assert player._should_force_ytdl_off(lookalike_url) is False


@pytest.mark.parametrize(
    "configured_server_url",
    [
        "",
        "http://192.168.1.50:8096",
    ],
)
@pytest.mark.parametrize(
    "untagged_url",
    [
        "https://myjellyfinblog.example/videos/123",
        "https://twitch.cdn.example/videos/999",
        "https://www.twitch.tv/videos/999",
        "https://cdn.example/items/42/trailer.mp4",
        "https://jellyfin-news.example/article",
        "http://192.168.1.50:8096/web/index.html",
    ],
)
def test_untagged_third_party_video_or_jellyfin_substring_urls_do_not_trigger_jellyfin_hydration(
    monkeypatch: pytest.MonkeyPatch,
    configured_server_url: str,
    untagged_url: str,
) -> None:
    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {
            "enabled": bool(configured_server_url),
            "server_url": configured_server_url,
        },
    )
    metadata_calls: list[str] = []
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_metadata",
        lambda item_id, **kw: metadata_calls.append(item_id) or {"title": "Hijacked"},
    )

    assert player._looks_like_jellyfin_media_url(untagged_url) is False

    original = {"url": untagged_url, "title": "stream"}
    hydrated = player._hydrate_jellyfin_resume_metadata(original)
    assert metadata_calls == []
    assert hydrated == original
    assert "provider" not in hydrated
    assert "jellyfin_item_id" not in hydrated


def test_configured_primary_server_and_explicit_jellyfin_items_still_hydrate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {"enabled": True, "server_url": "http://192.168.1.50:8096"},
    )
    monkeypatch.setattr(jellyfin_receiver, "session_token", lambda: "jf-tok")
    monkeypatch.setattr(jellyfin_receiver, "api_key", lambda: "")

    calls: list[tuple[str, str, str]] = []

    def _fake_meta(
        item_id: str,
        *,
        token_override: str = "",
        server_url_override: str = "",
        user_id_override: str = "",
    ) -> dict[str, object]:
        calls.append((item_id, token_override, server_url_override))
        return {"title": "Primary Movie", "resume_pos": 125.0}

    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", _fake_meta)

    primary_url = "http://192.168.1.50:8096/Videos/item-abc/stream?static=true"
    assert player._looks_like_jellyfin_media_url(primary_url) is True

    hydrated = player._hydrate_jellyfin_resume_metadata({"url": primary_url, "title": "stream"})
    assert calls == [("item-abc", "jf-tok", "http://192.168.1.50:8096")]
    assert hydrated["provider"] == "jellyfin"
    assert hydrated["jellyfin_item_id"] == "item-abc"
    assert hydrated["title"] == "Primary Movie"
    assert hydrated["resume_pos"] == 125.0


def test_live_semantics_preserve_continuous_feed_and_archived_broadcast_rules() -> None:
    assert media_identity.classify_item_live_semantics(
        {"url": "rtsp://192.168.1.20:554/cam1"}
    ) == media_identity.LiveSemantics(is_live=True, is_completable_broadcast=False)

    assert media_identity.classify_item_live_semantics(
        {"url": "https://iptv.invalid/src/ch1", "live_status": "was_live"}
    ) == media_identity.LiveSemantics(is_live=True, is_completable_broadcast=False)

    assert media_identity.classify_item_live_semantics(
        {"url": "https://www.youtube.com/live/live123"}
    ) == media_identity.LiveSemantics(is_live=True, is_completable_broadcast=True)

    assert media_identity.classify_item_live_semantics(
        {"url": "https://www.youtube.com/watch?v=abc&live=1"}
    ) == media_identity.LiveSemantics(is_live=True, is_completable_broadcast=True)

    # Archived /live/<id> replay with stale is_live=True stays non-completable on stall.
    assert media_identity.classify_item_live_semantics(
        {
            "url": "https://www.youtube.com/live/archive123",
            "provider": "youtube",
            "is_live": True,
            "live_status": "was_live",
        }
    ) == media_identity.LiveSemantics(is_live=True, is_completable_broadcast=False)

    for status in ("was_live", "not_live", "post_live", "is_upcoming"):
        assert media_identity.classify_item_live_semantics(
            {
                "url": "https://www.youtube.com/live/archive123",
                "provider": "youtube",
                "live_status": status,
            }
        ) == media_identity.LiveSemantics(is_live=False, is_completable_broadcast=False)

    # Twitch channel vs clips/VODs/reserved roots.
    assert media_identity.url_looks_like_live_stream("https://www.twitch.tv/somecaster", "twitch")
    assert not media_identity.url_looks_like_live_stream(
        "https://clips.twitch.tv/PopularClip", "twitch"
    )
    assert not media_identity.url_looks_like_live_stream(
        "https://www.twitch.tv/videos/12345", "twitch"
    )
    assert not media_identity.url_looks_like_live_stream(
        "https://www.twitch.tv/somecaster/clip/FunnyMoment", "twitch"
    )
    assert not media_identity.url_looks_like_live_stream(
        "https://www.twitch.tv/directory/gaming", "twitch"
    )

    # Non-http YouTube host lookalike scheme must not be treated as YouTube HTTP video.
    assert media_identity.is_youtube_url("rtsp://youtube.com/live") is False
    assert media_identity.youtube_id_from_url("rtsp://youtu.be/dQw4w9WgXcQ") is None
    assert public_media.rtsp_item_has_credentials(
        {"url": "rtsps://cam:secret@192.168.1.9:7441/live"}
    )


def test_youtube_id_strict_format_and_resolver_interpolation_quoting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import json

    for valid_url, expected in (
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/_-09AZaz_11", "_-09AZaz_11"),
        ("https://www.youtube-nocookie.com/embed/aqz-KE-bpKQ", "aqz-KE-bpKQ"),
        ("https://m.youtube.com/shorts/jNQXAC9IVRw", "jNQXAC9IVRw"),
        ("https://www.youtube.com/live/feiF4mTzfsU", "feiF4mTzfsU"),
    ):
        assert media_identity.youtube_id_from_url(valid_url) == expected

    for hostile_url in (
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/watch?v=toolong12345",
        "https://www.youtube.com/watch?v=../../admin",
        "https://www.youtube.com/watch?v=abc/def/ghi",
        "https://www.youtube.com/watch?v=abc\\def\\ghi",
        "https://www.youtube.com/watch?v=abc.def.ghi",
        "https://www.youtube.com/watch?v=abc%20defgh",
        "https://www.youtube.com/watch?v=abc def_ghi",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ%0A",
        "https://www.youtube.com/embed/..%2f..%2fx",
        "https://www.youtube.com/live/abc?def=ghi",
        "https://youtu.be/abc#defghij",
    ):
        assert media_identity.youtube_id_from_url(hostile_url) is None, hostile_url

    # Defense-in-depth: even if youtube_id_from_url is monkeypatched with unsafe chars,
    # resolver interpolation sites percent-encode with safe="".
    requested_urls: list[str] = []

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()

    def _capture_urlopen(url, *, timeout=15, allow_private=True):
        requested_urls.append(str(url))
        return _FakeResp(
            json.dumps(
                {
                    "title": "Safe Title",
                    "formatStreams": [{"url": "https://cdn.example.org/v.mp4", "mimeType": "video/mp4"}],
                }
            ).encode("utf-8")
        )

    monkeypatch.setattr(resolver, "youtube_id_from_url", lambda _u: "../admin?k=1#frag")
    monkeypatch.setattr(resolver.url_boundary, "safe_urlopen", _capture_urlopen)
    monkeypatch.setattr(resolver, "attach_local_thumbnail", lambda item: item)
    monkeypatch.setattr(resolver, "_runtime_settings", lambda: {})

    resolver.resolve_streams_invidious(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        base="https://invid.example.org",
    )
    assert (
        requested_urls[-1]
        == "https://invid.example.org/api/v1/videos/..%2Fadmin%3Fk%3D1%23frag?local=true"
    )

    assert (
        resolver.title_from_invidious(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            base="https://invid.example.org",
        )
        == "Safe Title"
    )
    assert (
        requested_urls[-1]
        == "https://invid.example.org/api/v1/videos/..%2Fadmin%3Fk%3D1%23frag"
    )

    assert (
        resolver._canonical_info_cache_key("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        == "https://www.youtube.com/watch?v=..%2Fadmin%3Fk%3D1%23frag"
    )
    built = resolver.make_item("https://www.youtube.com/watch?v=dQw4w9WgXcQ", lightweight=True)
    assert (
        built["thumbnail"]
        == "https://i.ytimg.com/vi/..%2Fadmin%3Fk%3D1%23frag/hqdefault.jpg"
    )


def test_media_identity_is_strict_leaf_module() -> None:
    path = APP_DIR / "media_identity.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    stdlib = sys.stdlib_module_names

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top in stdlib, f"media_identity.py must not import {alias.name!r}"
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                top = str(node.module or "").split(".", 1)[0]
                assert top in stdlib, f"media_identity.py must not import from {node.module!r}"
            else:
                assert node.level == 1, "media_identity.py may only use single-dot relative import"
                if node.module is None:
                    imported = {alias.name for alias in node.names}
                    assert imported == {"url_boundary"}, (
                        f"media_identity.py may only import url_boundary from package, got {imported}"
                    )
                else:
                    assert node.module == "url_boundary", (
                        f"media_identity.py may only import from .url_boundary, got .{node.module}"
                    )


def test_resolver_and_player_do_not_duplicate_provider_domains_or_substring_checks() -> None:
    forbidden_Assigned_names = {"_PROVIDER_DOMAINS", "_YOUTUBE_DOMAINS"}
    forbidden_literals = {
        "tiktokcdn",
        "byteoversea",
        "muscdn",
        "rtsp://",
        "rtsps://",
        "https://iptv.invalid",
        "https://plex.invalid/item",
    }

    for module_name in ("resolver.py", "player.py"):
        path = APP_DIR / module_name
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        assert target.id not in forbidden_Assigned_names, (
                            f"{module_name} defines duplicate {target.id}"
                        )
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                assert node.target.id not in forbidden_Assigned_names, (
                    f"{module_name} defines duplicate {node.target.id}"
                )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                for banned in forbidden_literals:
                    assert banned not in node.value, (
                        f"{module_name} still embeds literal {banned!r} in {node.value!r}"
                    )

    player_path = APP_DIR / "player.py"
    player_tree = ast.parse(player_path.read_text(encoding="utf-8"), filename=str(player_path))
    for node in ast.walk(player_tree):
        if isinstance(node, ast.Compare) and any(isinstance(op, ast.In) for op in node.ops):
            if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
                assert node.left.value.lower() not in {"jellyfin", "/videos/", "/items/"}, (
                    f"player.py still performs substring membership check on {node.left.value!r}"
                )
