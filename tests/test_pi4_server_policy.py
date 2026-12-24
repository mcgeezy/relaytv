# SPDX-License-Identifier: GPL-3.0-only
import io
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from relaytv_app import video_profile
from relaytv_app.integrations import (
    browse_service,
    jellyfin_receiver,
    jellyfin_service,
    plex_service,
)


PI4 = {"decode_profile": "arm_safe", "pi_generation": 4, "display_cap_height": 2160}
PI5 = dict(PI4, pi_generation=5)
BASE = "http://jf.test"


@pytest.mark.parametrize(
    "width,height,fps,expected",
    [
        (1920, 1080, 30, False),
        (1920, 1080, None, False),
        (1920, 1080, "59.94", True),
        (1280, 720, 50, True),
        (1920, 1440, 24, True),
        (2560, 1080, 24, True),
    ],
)
def test_shared_h264_policy(width, height, fps, expected):
    stream = dict(video_codec="h264", video_height=height, video_width=width, video_fps=fps)
    check = video_profile.codec_requires_transcode
    assert check(profile=PI4, **stream)[0] is expected
    assert check(profile=PI5, **stream) == (False, "direct_ok")


@pytest.mark.parametrize(
    "stream,media", [({"frameRate": "59.94"}, {}), ({}, {"videoFrameRate": "60p"})]
)
def test_plex_uses_available_fps(monkeypatch, stream, media):
    check = plex_service.PlexCatalogService._profile_requires_transcode
    media.update(videoCodec="h264", height=1080)
    part = {"Stream": [{"streamType": 1, **stream}]}
    monkeypatch.setattr(video_profile, "get_profile", lambda: PI4)
    assert check(media, part)
    monkeypatch.setattr(video_profile, "get_profile", lambda: PI5)
    assert not check(media, part)


@pytest.fixture(params=["primary", "custom"])
def jellyfin(request, monkeypatch):
    monkeypatch.delenv("RELAYTV_JELLYFIN_MAX_STREAMING_BITRATE", raising=False)
    monkeypatch.setattr(jellyfin_service.player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(jellyfin_receiver, "_catalog_request_inputs", lambda: (BASE, "tok", "u", 1))
    monkeypatch.setattr(jellyfin_receiver, "_build_emby_headers", lambda **kw: {})
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: {})
    monkeypatch.setattr(browse_service, "_resolve_custom_jf_auth", lambda s: (BASE, "tok", "u"))
    monkeypatch.setattr(browse_service, "_custom_jf_device_id", lambda: "device")
    bodies = []
    response = {"PlaySessionId": "session", "MediaSources": [{"Id": "selected"}]}

    def post(url, body, **kwargs):
        bodies.append(body)
        return response

    def open_http(req, **kwargs):
        return io.BytesIO(json.dumps(post(req.full_url, json.loads(req.data))).encode())

    monkeypatch.setattr(jellyfin_receiver, "_open_http", open_http)
    monkeypatch.setattr(browse_service, "_custom_jf_post_json", post)

    def select(
        profile=PI4, mode="auto", query="", stream=None, *, item=None, mid="selected", **settings
    ):
        monkeypatch.setattr(video_profile, "get_profile", lambda: profile)
        if query:
            response["MediaSources"][0]["TranscodingUrl"] = f"/Videos/id/master.m3u8?{query}"
        video = {"Type": "Video", "Codec": "h264", "Height": 1080, "Width": 1920}
        detail = jellyfin_receiver._normalize_catalog_item(
            item
            or {
                "MediaSources": [
                    {"Id": "default", "MediaStreams": [dict(video, RealFrameRate=24)]},
                    {"Id": "selected", "MediaStreams": [video | (stream or {"RealFrameRate": 60})]},
                ]
            },
            base="",
            token="",
        )
        args = dict(
            item_id="id",
            media_source_id=mid,
            settings=dict(settings, jellyfin_playback_mode=mode),
        )
        if request.param == "custom":
            return browse_service._resolve_custom_jf_playback_url({}, detail=detail, **args)
        monkeypatch.setattr(jellyfin_receiver, "get_item_detail", lambda *a, **kw: detail)
        return jellyfin_service.select_playback_url(
            source_url="", server_url=BASE, api_key="tok", **args
        )

    return select, bodies


@pytest.mark.parametrize(
    "query", ["", "VideoCodec=h264", "maxHeight=2160&MaxFrameRate=60&AllowVideoStreamCopy=true"]
)
def test_jellyfin_caps_playback_info_and_actual_hls_request(jellyfin, query):
    select, bodies = jellyfin
    result = select(query=query)
    assert result["mode"] == "transcode"
    (body,) = bodies
    assert (body["MaxHeight"], body["MaxFramerate"], body["MaxStreamingBitrate"]) == (
        1080,
        30,
        18_000_000,
    )
    assert body["EnableVideoStreamCopy"] is False
    params = parse_qs(urlsplit(result["url"]).query)
    assert params["MaxHeight"] == ["1080"] and params["MaxWidth"] == ["1920"]
    assert params["MaxFramerate"] == ["30"] and params["AllowVideoStreamCopy"] == ["false"]
    assert "MaxFrameRate" not in params and "maxHeight" not in params
    assert params["ApiKey"] == ["tok"]
    if query:
        assert params["PlaySessionId"] == ["session"]


@pytest.mark.parametrize("height,fps", [(2160, 60), (2160, 24), (1080, 60)])
def test_selected_source_without_codec_keeps_its_own_limits(jellyfin, height, fps):
    select, bodies = jellyfin
    stream = dict(
        Codec=None, Width=3840 if height == 2160 else 1920, Height=height, RealFrameRate=fps
    )
    assert select(stream=stream, mode="direct")["mode"] == "direct"
    assert not bodies
    result = select(stream=stream)
    assert result["mode"] == "transcode"
    (body,) = bodies
    assert body["MediaSourceId"] == "selected"
    params = parse_qs(urlsplit(result["url"]).query)
    assert params["MaxHeight"] == ["1080"] and params["MaxFramerate"] == ["30"]


def test_pi5_transcode_keeps_server_limits(jellyfin):
    select, bodies = jellyfin
    result = select(profile=PI5, mode="transcode", query="MaxHeight=2160&MaxFramerate=60")
    assert result["mode"] == "transcode"
    assert bodies[0]["MaxHeight"] == 2160 and "MaxFramerate" not in bodies[0]
    params = parse_qs(urlsplit(result["url"]).query)
    assert params["MaxHeight"] == ["2160"] and params["MaxFramerate"] == ["60"]


def test_jellyfin_preserves_lower_caps_and_average_fps(jellyfin):
    select, bodies = jellyfin
    result = select(
        profile=dict(PI4, display_cap_height=720),
        stream={"Height": 720, "Width": 1280, "RealFrameRate": 0, "AverageFrameRate": 50},
        query="MaxHeight=480&MaxFramerate=23.976",
    )
    assert result["mode"] == "transcode"
    assert bodies[0]["MaxHeight"] == 720 and bodies[0]["MaxStreamingBitrate"] == 8_000_000
    params = parse_qs(urlsplit(result["url"]).query)
    assert params["MaxHeight"] == ["480"] and params["MaxFramerate"] == ["23.976"]


def test_jellyfin_direct_and_verified_hevc(jellyfin):
    select, bodies = jellyfin
    assert select(mode="direct")["mode"] == "direct"
    assert select(profile=PI5)["mode"] == "direct"
    hevc = dict(
        Codec="hevc",
        BitDepth=10,
        Profile="Main 10",
        VideoRange="SDR",
        RealFrameRate=30,
        BitRate=8_000_000,
    )
    verified = dict(PI4, pi_hevc_verified=True)
    assert select(profile=verified, stream=hevc)["mode"] == "direct"
    assert not bodies
    result = select(profile=verified, stream=hevc, quality_mode="manual", quality_cap="720")
    assert result["mode"] == "transcode" and bodies[0]["MaxHeight"] == 720


@pytest.mark.parametrize("streams", [None, [], [{"Type": "Audio", "Codec": "aac"}]])
def test_default_version_keeps_item_video_limits(jellyfin, streams):
    select, bodies = jellyfin
    default = {"Id": "default"}
    if streams is not None:
        default["MediaStreams"] = streams
    item = {
        "MediaStreams": [
            {"Type": "Video", "Codec": "h264", "Height": 2160, "Width": 3840, "RealFrameRate": 60}
        ],
        "MediaSources": [default, {"Id": "alternate"}],
    }
    assert select(item=item, mid="default")["mode"] == "transcode"
    assert bodies[0]["MediaSourceId"] == "default"
    # A different version with no metadata must not inherit the 4K default.
    assert select(item=item, mid="alternate")["mode"] == "direct"
    assert len(bodies) == 1


def test_explicit_primary_version_owns_fallback_metadata(jellyfin):
    select, _ = jellyfin
    item = {
        "PrimaryMediaSourceId": "primary",
        "MediaStreams": [{"Type": "Video", "Codec": "h264", "Height": 2160}],
        "MediaSources": [
            {"Id": "other", "MediaStreams": [{"Type": "Video", "Height": 720}]},
            {"Id": "primary"},
        ],
    }
    assert select(item=item, mid="primary")["mode"] == "transcode"
    assert select(item=item, mid="other")["mode"] == "direct"


def test_unlisted_primary_does_not_change_first_alternate(jellyfin):
    select, _ = jellyfin
    item = {
        "PrimaryMediaSourceId": "primary",
        "MediaStreams": [{"Type": "Video", "Height": 2160}],
        "MediaSources": [{"Id": "alternate"}, {"Id": "other"}],
    }
    assert select(item=item, mid="alternate")["mode"] == "direct"


@pytest.mark.parametrize("profile", [PI5, {"decode_profile": "intel_amd64_vaapi"}])
def test_display_limit_applies_without_codec_on_other_hosts(jellyfin, profile):
    select, bodies = jellyfin
    profile = dict(profile, display_cap_height=1080)
    for height, expected in [(1080, "direct"), (2160, "transcode")]:
        stream = {"Codec": None, "Height": height, "RealFrameRate": 24}
        assert select(profile=profile, stream=stream)["mode"] == expected
    (body,) = bodies
    assert body["MaxHeight"] == 1080 and "MaxFramerate" not in body
