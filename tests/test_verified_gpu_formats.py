# SPDX-License-Identifier: GPL-3.0-only
"""Verified desktop hardware-decode results steer automatic stream choices."""
from unittest.mock import MagicMock

import pytest

import yt_dlp
from yt_dlp.utils import FormatSorter

from relaytv_app import postlive_relay, video_profile, ytdlp_format_policy
from relaytv_app.integrations import browse_service, jellyfin_receiver, jellyfin_service

ALL_TRUE = {"h264": True, "hevc": True, "hevc10": True, "vp9": True, "av1": True}
ALL_FALSE = {key: False for key in ALL_TRUE}


def desktop(codecs=None, status="verified", **extra):
    profile = {
        "arch": "x86_64",
        "decode_profile": "intel_amd64_vaapi",
        "display_cap_height": 2160,
        "av1_allowed": True,
        "pi_generation": None,
        "hardware_decode": {
            "backend": "vaapi",
            "status": status,
            "codecs": dict(ALL_TRUE if codecs is None else codecs),
            "cached": True,
        },
    }
    profile.update(extra)
    return profile


STREAMS = {
    "h264": {"video_codec": "h264", "video_bit_depth": 8, "video_profile": "High"},
    "hevc": {"video_codec": "hevc", "video_bit_depth": 8, "video_profile": "Main"},
    "hevc10": {"video_codec": "h265", "video_bit_depth": 10, "video_profile": "Main 10"},
    "vp9": {"video_codec": "vp9", "video_bit_depth": 8, "video_profile": "Profile 0"},
    "av1": {"video_codec": "av1", "video_bit_depth": 8, "video_profile": "Main"},
}


def stream(key, height):
    return dict(
        STREAMS[key],
        video_width=height * 16 // 9,
        video_height=height,
        video_fps=24,
        video_bitrate=12_000_000,
        video_range="SDR",
    )


def check(detail, profile):
    return jellyfin_service.auto_prefers_transcode(item_detail=detail, profile=profile)


@pytest.mark.parametrize("key", sorted(STREAMS))
def test_unsupported_codec_transcodes_only_above_1080p(key):
    profile = desktop(dict(ALL_TRUE, **{key: False}), status="partial")
    assert check(stream(key, 2160), profile) == (True, "hwdec_unsupported_high_res")
    # Software decode of a reasonable stream stays direct.
    assert check(stream(key, 1080), profile) == (False, "direct_ok")
    # Codecs that did verify keep direct-playing at 4K.
    for other in sorted(set(STREAMS) - {key}):
        assert check(stream(other, 2160), profile) == (False, "direct_ok"), other


def test_failed_probe_counts_as_software_decode():
    profile = desktop(ALL_FALSE, status="failed")
    profile["hardware_decode"]["backend"] = ""
    assert check(stream("hevc", 2160), profile) == (True, "hwdec_unsupported_high_res")


@pytest.mark.parametrize("key", sorted(STREAMS))
def test_verified_codecs_direct_play_at_4k(key):
    assert check(stream(key, 2160), desktop()) == (False, "direct_ok")


@pytest.mark.parametrize(
    "profile",
    [
        desktop(ALL_FALSE, status="pending"),
        desktop(ALL_FALSE, status="unavailable"),
        desktop(ALL_FALSE, status="disabled"),
        desktop({}),
        desktop({"h264": True}),
        {k: v for k, v in desktop().items() if k != "hardware_decode"},
    ],
)
def test_missing_or_unprobed_results_keep_existing_policy(profile):
    for key in sorted(STREAMS):
        assert check(stream(key, 2160), profile) == (False, "direct_ok"), key


def test_missing_stream_metadata_is_not_a_blanket_transcode():
    profile = desktop(ALL_FALSE, status="failed")
    assert check({"video_codec": "hevc"}, profile) == (False, "direct_ok")
    assert check(dict(stream("hevc", 2160), video_codec=""), profile) == (False, "direct_ok")


def test_verified_hevc10_overrides_vaapi_heuristic():
    generic = desktop(decode_profile="vaapi_generic", vaapi_hevc_10bit=False)
    assert check(stream("hevc10", 1080), generic) == (False, "direct_ok")
    unverified = desktop(dict(ALL_TRUE, hevc10=False), decode_profile="vaapi_generic")
    assert check(stream("hevc10", 1080), unverified) == (True, "limited_hevc_10bit_support")


def test_existing_guards_still_win_over_verified_support():
    assert check(stream("hevc", 2160), desktop(display_cap_height=1080)) == (
        True,
        "exceeds_display_cap",
    )
    assert check(stream("av1", 2160), desktop(av1_allowed=False)) == (True, "av1_not_allowed")
    dv5 = dict(stream("hevc10", 2160), video_range="DOVI", dv_profile=5)
    assert check(dv5, desktop()) == (True, "hdr_unsupported")


PI = {
    "arch": "aarch64",
    "decode_profile": "arm_safe",
    "pi_generation": 4,
    "pi_hevc_verified": True,
    "display_cap_height": 2160,
}
LEGACY = {"arch": "x86_64", "decode_profile": "software", "display_cap_height": 2160}


@pytest.mark.parametrize("base", [PI, dict(PI, pi_generation=5), LEGACY])
@pytest.mark.parametrize("height", [720, 1080, 2160])
def test_pi_and_legacy_profiles_ignore_probe_results(base, height):
    probed = dict(base, hardware_decode={"backend": "drm", "status": "partial", "codecs": ALL_FALSE})
    trusted = dict(base, hardware_decode={"backend": "drm", "status": "verified", "codecs": ALL_TRUE})
    for key in sorted(STREAMS):
        expected = check(stream(key, height), base)
        assert check(stream(key, height), probed) == expected, key
        assert check(stream(key, height), trusted) == expected, key


def test_jellyfin_selection_keeps_subtitles_and_manual_modes(monkeypatch):
    profile = desktop(dict(ALL_TRUE, hevc=False), status="partial")
    detail = dict(stream("hevc", 2160), subtitle_streams=[{"index": 2, "codec": "pgssub"}])
    monkeypatch.setattr(video_profile, "get_profile", lambda: profile)
    monkeypatch.setattr(jellyfin_service.player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", lambda *a, **kw: detail)
    monkeypatch.setattr(jellyfin_receiver, "resolve_playback_url", lambda *a, **kw: {"url": "hls"})
    monkeypatch.setattr(
        browse_service, "_resolve_custom_jf_auth", lambda server: ("http://example.test", "", "")
    )
    opts = dict(
        item_id="id",
        source_url="source",
        server_url="",
        api_key="",
        settings={"jellyfin_playback_mode": "auto"},
    )
    select = jellyfin_service.select_playback_url
    picked = select(**opts)
    assert (picked["mode"], picked["reason"]) == ("transcode", "hwdec_unsupported_high_res")
    custom = browse_service._resolve_custom_jf_playback_url(
        {}, detail=detail, item_id="id", settings=opts["settings"]
    )
    assert custom["mode"] == "transcode"
    assert select(**dict(opts, settings={"jellyfin_playback_mode": "direct"}))["mode"] == "direct"

    detail.update(video_height=1080, video_width=1920)
    assert select(**opts)["mode"] == "direct"
    assert select(**opts, subtitle_stream_index="2")["reason"] == "image_subtitle_burn_in"


@pytest.fixture
def ytdlp_env(monkeypatch):
    for key in ("YTDLP_FORMAT_YOUTUBE", "RELAYTV_DISPLAY_CAP_HEIGHT", "RELAYTV_ARM_DEFAULT_QUALITY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", "0")
    rc = MagicMock()
    rc.snapshot.return_value.raw.side_effect = lambda *args, **kwargs: ""
    monkeypatch.setattr(ytdlp_format_policy, "runtime_config", rc)
    monkeypatch.setattr(ytdlp_format_policy.platform, "machine", lambda: "x86_64")


def youtube(profile, **settings):
    return ytdlp_format_policy.effective_ytdlp_format(
        dict({"quality_mode": "auto"}, **settings), provider="youtube", profile=profile
    )


def high_res_pick(fmt):
    return fmt.split("/")[0]


def _yt(fid, vcodec, height, acodec="none", ext="mp4"):
    return {
        "format_id": fid, "url": f"https://example.test/{fid}", "protocol": "https",
        "ext": ext, "vcodec": vcodec, "acodec": acodec, "height": height,
        "width": height * 16 // 9 if height else None, "fps": 30 if height else None,
        "tbr": (height or 1) / 10,
    }


YT_FULL = [
    _yt("18", "avc1.42001E", 360, acodec="mp4a.40.2"),
    _yt("134", "avc1.4d401e", 360),
    _yt("137", "avc1.640028", 1080),
    _yt("248", "vp9", 1080, ext="webm"),
    _yt("313", "vp9", 2160, ext="webm"),
    _yt("399", "av01.0.08M.08", 1080),
    _yt("401", "av01.0.12M.08", 2160),
    _yt("140", "none", None, acodec="mp4a.40.2", ext="m4a"),
]
# H.264 tops out at 360p, as on many uploads.
YT_LOW_AVC = [f for f in YT_FULL if f["format_id"] != "137"]


def _ydl_pick(fmt, formats):
    """Video format id real yt-dlp selects from a yt-dlp-sorted format table."""
    ydl = yt_dlp.YoutubeDL({"quiet": True})
    table = sorted((dict(f) for f in formats), key=FormatSorter(ydl, []).calculate_preference)
    picked = next(ydl.build_format_selector(fmt)(
        {"formats": table, "has_merged_format": False, "incomplete_formats": False}
    ))
    return (picked.get("requested_formats") or [picked])[0]["format_id"]


def ydl_pick(fmt, formats):
    # post_live downloads the split video selection on its own; it must agree.
    video, audio = postlive_relay.split_format_expression(fmt)
    assert audio and audio.startswith("bestaudio")
    merged = _ydl_pick(fmt, formats)
    assert _ydl_pick(video, formats) == merged, (fmt, video)
    return merged


@pytest.mark.parametrize(
    "codecs, extra, full, low_avc",
    [
        (ALL_TRUE, {}, {"313", "401"}, {"313", "401"}),
        (dict(ALL_TRUE, vp9=False), {}, {"401"}, {"401"}),
        (dict(ALL_TRUE, av1=False), {}, {"313"}, {"313"}),
        # Verified AV1 beats a stale heuristic av1_hwdec=False.
        (dict(ALL_TRUE, vp9=False), {"av1_hwdec": False}, {"401"}, {"401"}),
        (ALL_FALSE, {}, {"137"}, {"248", "399"}),
        (dict(ALL_TRUE, vp9=False), {"av1_allowed": False}, {"137"}, {"248"}),
    ],
)
def test_ytdlp_real_selection_avoids_software_4k(ytdlp_env, codecs, extra, full, low_avc):
    fmt = youtube(desktop(codecs, status="partial", **extra))
    assert ydl_pick(fmt, YT_FULL) in full
    # Never a 360p H.264 rendition while a 1080p VP9/AV1 one exists.
    assert ydl_pick(fmt, YT_LOW_AVC) in low_avc


def test_ytdlp_unchanged_at_1080p_unknown_pi_and_manual(ytdlp_env, monkeypatch):
    unsupported = desktop(ALL_FALSE, status="failed")
    capped = youtube(unsupported, quality_cap="1080")
    assert "vp9" not in capped
    assert "vcodec!*=av01" in capped
    assert ydl_pick(capped, YT_FULL) == "248"
    assert ydl_pick(capped, [f for f in YT_FULL if f["format_id"] in {"399", "140"}]) == "399"

    # Verified HW AV1 keeps direct <=1080p AV1 selection without exclusion.
    assert youtube(desktop(), quality_cap="1080") == (
        "bestvideo[height<=1080][fps<=60]+bestaudio/best[height<=1080]/best"
    )
    assert youtube(desktop(ALL_FALSE, status="pending")) == youtube(desktop())

    # Default settings' implicit 1080p ytdlp_format must not cap 4K displays in auto mode.
    default_auto_settings = {
        "quality_mode": "auto_profile",
        "quality_cap": "",
        "ytdlp_format": "bestvideo[vcodec!*=av01][height<=1080][fps<=60]+bestaudio/best[vcodec!*=av01]/best",
    }
    no_av1_4k = desktop(dict(ALL_TRUE, av1=False), status="partial")
    fmt_4k_default = ytdlp_format_policy.effective_ytdlp_format(
        default_auto_settings,
        provider="youtube",
        profile=no_av1_4k,
    )
    assert ydl_pick(fmt_4k_default, YT_FULL) == "313"

    # On a 4K display without AV1 HW decode, a 720p video still prefers HW VP9 over SW AV1.
    yt_720 = [
        _yt("298", "avc1.4d4020", 720),
        _yt("302", "vp9", 720, ext="webm"),
        _yt("398", "av01.0.05M.08", 720),
        _yt("140", "none", None, acodec="mp4a.40.2", ext="m4a"),
    ]
    assert ydl_pick(fmt_4k_default, yt_720) == "302"

    # At <=1080p without AV1 HW decode, HD AV1 beats 360p H.264 (never degrades to SD),
    # while 480p H.264 still beats 480p AV1 when no HD track exists.
    fmt_1080_no_av1 = youtube(desktop(dict(ALL_TRUE, av1=False), status="partial", display_cap_height=1080))
    yt_sd_h264_hd_av1 = [
        _yt("134", "avc1.4d401e", 360),
        _yt("399", "av01.0.08M.08", 1080),
        _yt("140", "none", None, acodec="mp4a.40.2", ext="m4a"),
    ]
    assert ydl_pick(fmt_1080_no_av1, yt_sd_h264_hd_av1) == "399"
    yt_480_only = [
        _yt("135", "avc1.4d401f", 480),
        _yt("397", "av01.0.04M.08", 480),
        _yt("140", "none", None, acodec="mp4a.40.2", ext="m4a"),
    ]
    assert ydl_pick(fmt_1080_no_av1, yt_480_only) == "135"

    # Muxed-only catalogs must apply the same HD preference and height cap
    # without degrading to 360p or bypassing the cap to 2160p AV1.
    muxed_sd_avc_hd_av1 = [
        _yt("18", "avc1.42001E", 360, acodec="mp4a.40.2"),
        _yt("m1080", "av01.0.08M.08", 1080, acodec="mp4a.40.2"),
    ]
    assert _ydl_pick(fmt_1080_no_av1, muxed_sd_avc_hd_av1) == "m1080"
    assert _ydl_pick(fmt_4k_default, muxed_sd_avc_hd_av1) == "m1080"

    muxed_1080_2160_av1 = [
        _yt("m1080", "av01.0.08M.08", 1080, acodec="mp4a.40.2"),
        _yt("m2160", "av01.0.12M.08", 2160, acodec="mp4a.40.2"),
    ]
    assert _ydl_pick(fmt_1080_no_av1, muxed_1080_2160_av1) == "m1080"
    assert _ydl_pick(fmt_4k_default, muxed_1080_2160_av1) == "m1080"

    muxed_1080_av1_2160_vp9 = [
        _yt("m1080", "av01.0.08M.08", 1080, acodec="mp4a.40.2"),
        _yt("m2160", "vp9", 2160, acodec="opus", ext="webm"),
    ]
    assert _ydl_pick(fmt_4k_default, muxed_1080_av1_2160_vp9) == "m2160"

    # Missing FPS metadata on a <=1080p muxed track must still respect the height cap.
    muxed_1080_unknown_fps_vs_4k60 = [
        {**_yt("m1080u", "av01.0.08M.08", 1080, acodec="mp4a.40.2"), "fps": None},
        {**_yt("m2160", "av01.0.12M.08", 2160, acodec="mp4a.40.2"), "fps": 60},
    ]
    assert _ydl_pick(fmt_1080_no_av1, muxed_1080_unknown_fps_vs_4k60) == "m1080u"

    fmt_480_no_av1 = youtube(desktop(dict(ALL_TRUE, av1=False), status="partial", display_cap_height=480))
    muxed_480_unknown_fps_vs_1080 = [
        {**_yt("m480u", "av01.0.04M.08", 480, acodec="mp4a.40.2"), "fps": None},
        {**_yt("m1080", "av01.0.08M.08", 1080, acodec="mp4a.40.2"), "fps": 60},
    ]
    assert _ydl_pick(fmt_480_no_av1, muxed_480_unknown_fps_vs_1080) == "m480u"

    pi = dict(PI, av1_allowed=True)
    probed_pi = dict(pi, hardware_decode={"backend": "drm", "status": "partial", "codecs": ALL_FALSE})
    assert youtube(probed_pi) == youtube(pi)

    manual = youtube(unsupported, quality_mode="manual", ytdlp_format="bv*+ba/b")
    assert manual == "bv*+ba/b"
    monkeypatch.setenv("YTDLP_FORMAT_YOUTUBE", "bestvideo+bestaudio")
    assert youtube(unsupported) == "bestvideo+bestaudio"


def test_verified_av1_beats_stale_hwdec_flag_but_not_av1_allowed():
    stale = desktop(av1_hwdec=False)
    assert check(stream("av1", 2160), stale) == (False, "direct_ok")
    assert check(stream("av1", 2160), desktop(ALL_TRUE, status="pending", av1_hwdec=False)) == (
        True,
        "av1_software_high_res",
    )
    assert check(stream("av1", 2160), dict(stale, av1_allowed=False)) == (True, "av1_not_allowed")


@pytest.mark.parametrize(
    "bit_depth, name",
    [(12, "Main 12"), (10, "Rext"), (10, "Main 4:2:2 10"), (8, "Main 4:4:4"), (10, "Main 444 10")],
)
def test_hevc_main10_result_never_covers_12bit_or_rext(bit_depth, name):
    assert video_profile.hwdec_codec_key("hevc", bit_depth, name) == ""
    detail = dict(stream("hevc10", 1080), video_bit_depth=bit_depth, video_profile=name)
    generic = desktop(decode_profile="vaapi_generic", vaapi_hevc_10bit=False)
    if bit_depth > 8:
        assert check(detail, generic) == (True, "limited_hevc_10bit_support")
    # A passing Main/Main 10 probe proves nothing at 4K; a failing one still counts.
    detail.update(video_height=2160, video_width=3840)
    assert check(detail, desktop()) == (False, "direct_ok")
    failed = desktop(dict(ALL_TRUE, hevc=False, hevc10=False), status="partial")
    assert check(detail, failed) == (True, "hwdec_unsupported_high_res")


@pytest.mark.parametrize(
    "h264, cap, settings, env, expected",
    [
        (False, 2160, {}, None, (1080, 18_000_000)),
        (False, 0, {}, None, (1080, 18_000_000)),
        (False, 2160, {"quality_mode": "manual", "quality_cap": "2160"}, None, (1080, 18_000_000)),
        (False, 720, {}, None, (720, 8_000_000)),
        (False, 2160, {"quality_mode": "manual", "quality_cap": "480"}, None, (1080, 4_000_000)),
        (False, 2160, {}, "50000000", (1080, 50_000_000)),
        (True, 2160, {}, None, (2160, 35_000_000)),
    ],
)
def test_h264_software_caps_every_jellyfin_transcode_target(
    monkeypatch, h264, cap, settings, env, expected
):
    if env is None:
        monkeypatch.delenv("RELAYTV_JELLYFIN_MAX_STREAMING_BITRATE", raising=False)
    else:
        monkeypatch.setenv("RELAYTV_JELLYFIN_MAX_STREAMING_BITRATE", env)
    profile = desktop(dict(ALL_TRUE, h264=h264), status="partial", display_cap_height=cap)
    detail = stream("hevc10", 2160)
    monkeypatch.setattr(video_profile, "get_profile", lambda: profile)
    monkeypatch.setattr(jellyfin_service.player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", lambda *a, **kw: detail)
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: {})
    targets = []

    def primary(*args, max_height=None, max_streaming_bitrate=0, **kwargs):
        targets.append((max_height or 0, max_streaming_bitrate))
        return {}  # falls through to the master.m3u8 URL built from the same limits

    def custom_post(url, body=None, **kwargs):
        targets.append((body.get("MaxHeight", 0), body["MaxStreamingBitrate"]))
        return {}

    monkeypatch.setattr(jellyfin_receiver, "resolve_playback_url", primary)
    monkeypatch.setattr(browse_service, "_custom_jf_post_json", custom_post)
    monkeypatch.setattr(
        browse_service, "_resolve_custom_jf_auth", lambda server: ("http://jf.test", "tok", "uid")
    )
    urls = []
    for mode in ("transcode", "direct"):
        run = dict(settings, jellyfin_playback_mode=mode)
        urls.append(jellyfin_service.select_playback_url(
            item_id="id", source_url="", server_url="http://jf.test", api_key="tok", settings=run
        ))
        urls.append(browse_service._resolve_custom_jf_playback_url(
            {"id": "s"}, "id", detail=detail, settings=run
        ))
    assert targets == [expected, expected]
    height = f"MaxHeight={expected[0]}"
    assert [(u["mode"], height in u["url"]) for u in urls] == [
        ("transcode", True), ("transcode", True), ("direct", False), ("direct", False)
    ]
    for url in urls[:2]:
        assert f"MaxStreamingBitrate={expected[1]}" in url["url"]


@pytest.mark.parametrize("cap", [1080, 2160])
@pytest.mark.parametrize("muxed", [True, False])
def test_hd_without_fps_beats_known_sd_on_software_av1(ytdlp_env, cap, muxed):
    fmt = youtube(desktop(dict(ALL_TRUE, av1=False), status="partial", display_cap_height=cap))
    audio = "opus" if muxed else "none"
    formats = [
        _yt("sd", "avc1", 360, acodec=audio),
        dict(_yt("hd", "vp9", 1080, acodec=audio), fps=None),
        dict(_yt("too-fast", "vp9", 1080, acodec=audio), fps=120),
    ]
    if not muxed:
        formats.append(_yt("audio", "none", None, acodec="opus"))
    assert _ydl_pick(fmt, formats) == "hd"
