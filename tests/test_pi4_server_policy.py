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


@pytest.mark.parametrize(
    "profile,expected_res,expected_fps",
    [
        (PI4, "1920x1080", "30"),
        (dict(PI4, display_cap_height=720), "1280x720", "30"),
        ({"decode_profile": "intel_amd64_vaapi", "display_cap_height": 1080}, "1920x1080", None),
        (
            {
                "arch": "x86_64",
                "decode_profile": "intel_amd64_vaapi",
                "display_cap_height": 2160,
                "hardware_decode": {"status": "partial", "codecs": {"h264": False}},
            },
            "1920x1080",
            None,
        ),
        (PI5, "3840x2160", None),
    ],
)
def test_plex_transcode_query_caps_resolution_and_pi4_fps(
    monkeypatch, profile, expected_res, expected_fps
):
    monkeypatch.setattr(video_profile, "get_profile", lambda: profile)
    query = plex_service.catalog_service._transcode_query(
        "/library/metadata/160",
        media_index=0,
        part_index=0,
        session_id="sess-1",
        start_pos=None,
        direct_play=False,
        media={"container": "mkv", "videoCodec": "hevc", "audioCodec": "aac"},
        max_bitrate=0,
        audio_stream_id="",
        subtitle_stream_id="",
    )
    assert query["videoResolution"] == expected_res
    w, h = expected_res.split("x")
    extra = str(query.get("X-Plex-Client-Profile-Extra") or "")
    assert f"name=video.width&value={w}&isRequired=true&replace=true" in extra
    assert f"name=video.height&value={h}&isRequired=true&replace=true" in extra
    if expected_fps:
        assert f"name=video.frameRate&value={expected_fps}&replace=true" in extra
    else:
        assert "video.frameRate" not in extra

    # Direct-play queries keep videoResolution for fallback transcodes without
    # adding restrictive width/height profile limits that could block 1088p files.
    dp_query = plex_service.catalog_service._transcode_query(
        "/library/metadata/6",
        media_index=0,
        part_index=0,
        session_id="sess-2",
        start_pos=None,
        direct_play=True,
        media={"container": "mkv", "videoCodec": "hevc", "audioCodec": "eac3"},
        max_bitrate=0,
        audio_stream_id="",
        subtitle_stream_id="",
    )
    assert dp_query["videoResolution"] == expected_res
    dp_extra = str(dp_query.get("X-Plex-Client-Profile-Extra") or "")
    assert "add-direct-play-profile(" in dp_extra
    assert "video.width" not in dp_extra
    assert "video.frameRate" not in dp_extra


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
        result = select(profile=profile, stream=stream)
        assert result["mode"] == expected
    (body,) = bodies
    assert body["MaxHeight"] == 1080 and "MaxFramerate" not in body
    params = parse_qs(urlsplit(result["url"]).query)
    assert params["MaxHeight"] == ["1080"]
    assert params["MaxWidth"] == ["1920"]
    assert params["AllowVideoStreamCopy"] == ["false"]
    assert "MaxFramerate" not in params


def test_plex_pi4_verified_hevc_direct_plays_when_video_range_omitted(monkeypatch):
    check = plex_service.PlexCatalogService._profile_requires_transcode
    verified_pi4 = dict(PI4, pi_hevc_verified=True)
    monkeypatch.setattr(video_profile, "get_profile", lambda: verified_pi4)
    sdr_media = {"videoCodec": "hevc", "height": 1080, "width": 1920, "bitrate": 8000}
    sdr_part = {
        "Stream": [{"streamType": 1, "codec": "hevc", "bitDepth": 10, "profile": "main 10", "frameRate": "23.976"}]
    }
    assert check(sdr_media, sdr_part) is False
    # Integer/string DOVIPresent still triggers HDR transcode on Pi 4.
    for dovi_val in (True, 1, "1"):
        dovi_part = {
            "Stream": [
                {
                    "streamType": 1,
                    "codec": "hevc",
                    "bitDepth": 10,
                    "profile": "main 10",
                    "frameRate": "23.976",
                    "DOVIPresent": dovi_val,
                }
            ]
        }
        assert check(sdr_media, dovi_part) is True

    # Contradictory HDR transfer characteristics still trigger transcode even if videoRange is SDR.
    hdr_trc_part = {
        "Stream": [
            {
                "streamType": 1,
                "codec": "hevc",
                "bitDepth": 10,
                "profile": "main 10",
                "frameRate": "23.976",
                "videoRange": "SDR",
                "colorTrc": "smpte2084",
            }
        ]
    }
    assert check(sdr_media, hdr_trc_part) is True


def test_plex_fallback_transcode_rebuilds_query_with_pi4_fps_limit(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(video_profile, "get_profile", lambda: PI4)
    svc = plex_service.catalog_service
    decision_queries: list[dict] = []

    def fake_decision(_session, query):
        decision_queries.append(dict(query))
        return "transcode"

    fake_session = SimpleNamespace(
        machine_id="m1",
        client=SimpleNamespace(),
    )
    monkeypatch.setattr(svc.auth_manager, "selected_server_session", lambda: fake_session)
    monkeypatch.setattr(svc.auth_manager, "assert_server_session_current", lambda _s: None)
    monkeypatch.setattr(
        svc, "_resolve", lambda _s, _id, expected_kind="item": {"path": "/library/metadata/6"}
    )
    monkeypatch.setattr(
        svc,
        "_fetch_item_record",
        lambda _s, _p: {
            "ratingKey": "6",
            "key": "/library/metadata/6",
            "title": "Demo",
            "Media": [
                {
                    "id": "m1",
                    "container": "mkv",
                    "videoCodec": "h264",
                    "audioCodec": "eac3",
                    "height": 1080,
                    "width": 1920,
                    "Part": [
                        {
                            "id": "p1",
                            "key": "/library/parts/1/file.mkv",
                            "Stream": [{"streamType": 1, "codec": "h264", "frameRate": "23.976"}],
                        }
                    ],
                }
            ],
        },
    )
    monkeypatch.setattr(svc, "_playback_decision", fake_decision)
    monkeypatch.setattr(plex_service.state, "get_settings", lambda: {})
    refs: list[tuple[str, str]] = []

    def fake_ref(_s, kind, path, _cat):
        refs.append((kind, path))
        return "stream-ref-1"

    monkeypatch.setattr(svc, "_reference", fake_ref)
    try:
        resolved = svc.resolve_playback_item(
            {"provider": "plex", "plex_item_id": "6", "url": "https://plex.invalid/item/6"}
        )
    finally:
        plex_service.stop_transcode_stream("http://127.0.0.1:8787/plex/stream/stream-ref-1")

    assert resolved["plex_stream_mode"] == "transcode"
    assert len(decision_queries) == 2
    assert decision_queries[0]["directPlay"] == 1
    assert decision_queries[1]["directPlay"] == 0
    assert "name=video.frameRate&value=30&replace=true" in str(
        decision_queries[1].get("X-Plex-Client-Profile-Extra") or ""
    )
    assert refs and refs[-1][0] == "transcode_stream"
    assert "video.frameRate" in refs[-1][1] or "video.frameRate" in parse_qs(
        urlsplit(refs[-1][1]).query
    ).get("X-Plex-Client-Profile-Extra", [""])[0]


def test_custom_plex_fallback_transcode_rebuilds_query_with_pi4_fps_limit(monkeypatch):
    monkeypatch.setattr(video_profile, "get_profile", lambda: PI4)
    decision_queries: list[dict] = []

    class _FakeClient:
        def get(self, path, query=None, **_kw):
            if path == plex_service.TRANSCODE_DECISION_PATH:
                decision_queries.append(dict(query or {}))
                return {
                    "MediaContainer": {
                        "generalDecisionCode": 1001,
                        "Metadata": [{"Media": [{"Part": [{"decision": "transcode"}]}]}],
                    }
                }
            return {
                "MediaContainer": {
                    "Metadata": [
                        {
                            "ratingKey": "6",
                            "key": "/library/metadata/6",
                            "type": "movie",
                            "title": "Custom Demo",
                            "Media": [
                                {
                                    "id": "m1",
                                    "container": "mkv",
                                    "videoCodec": "h264",
                                    "audioCodec": "eac3",
                                    "height": 1080,
                                    "width": 1920,
                                    "Part": [
                                        {
                                            "id": "p1",
                                            "key": "/library/parts/1/file.mkv",
                                            "Stream": [
                                                {
                                                    "streamType": 1,
                                                    "codec": "h264",
                                                    "frameRate": "23.976",
                                                }
                                            ],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            }

    server = {"id": "srv_custom_plex", "type": "plex", "enabled": True, "url": "http://plex.custom"}
    monkeypatch.setattr(
        browse_service,
        "_custom_plex_item_source",
        lambda _raw: (server, "/library/metadata/6"),
    )
    monkeypatch.setattr(
        browse_service,
        "_custom_plex_client",
        lambda _srv: _FakeClient(),
    )
    monkeypatch.setattr(
        browse_service.state,
        "get_settings",
        lambda: {"plex_max_bitrate": 8000},
    )
    resolved = browse_service.resolve_custom_plex_playback_item(
        {"provider": "plex", "plex_item_id": "ms2~srv_custom_plex~item~6"}
    )
    assert resolved["plex_stream_mode"] == "transcode"
    assert len(decision_queries) == 2
    assert decision_queries[0]["directPlay"] == 1
    assert decision_queries[1]["directPlay"] == 0
    assert "name=video.frameRate&value=30&replace=true" in str(
        decision_queries[1].get("X-Plex-Client-Profile-Extra") or ""
    )
