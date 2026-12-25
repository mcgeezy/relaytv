# SPDX-License-Identifier: GPL-3.0-only
"""Offline Pi 4 stream selection through yt-dlp's real sorter and selector."""

import subprocess

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.utils import FormatSorter

from relaytv_app import postlive_relay, resolver, video_profile, ytdlp_format_policy as policy
from relaytv_app.config import runtime_config
from smoke_support import _patch_resolver_ytdlp_env

PI4 = {"pi_generation": 4, "decode_profile": "arm_safe", "display_cap_height": 2160}
AVC = "avc1.640028"
AAC = "mp4a.40.2"


@pytest.fixture(autouse=True)
def pi_environment(monkeypatch, ytdlp_format_unset):
    for key in (
        "RELAYTV_PI_GENERATION",
        "RELAYTV_QUALITY_CAP",
        "RELAYTV_QUALITY_MODE",
        "RELAYTV_DISPLAY_CAP_HEIGHT",
        "RELAYTV_ARM_DEFAULT_QUALITY",
        "RELAYTV_YOUTUBE_PROGRESSIVE_FIRST",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RELAYTV_AUTO_STREAM_PROFILE", "1")
    monkeypatch.setenv("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", "1")
    monkeypatch.setattr(policy.platform, "machine", lambda: "aarch64")
    runtime_config.refresh_from_env()


def stream(fid, height, fps=30, video=AVC, audio="none", protocol="https"):
    return {
        "format_id": fid,
        "url": f"https://example.test/{fid}",
        "ext": "mp4",
        "protocol": protocol,
        "height": height,
        "width": height * 16 // 9 if height else None,
        "fps": fps,
        "vcodec": video,
        "acodec": audio,
    }


AUDIO = stream("140", None, None, "none", AAC)
SPLIT = [
    stream("18", 360, audio=AAC),
    stream("135", 480),
    stream("136", 720),
    stream("137", 1080, 29.97),
    stream("299", 1080, 60),
    dict(stream("wide", 1080), width=2560),
    stream("vp9", 1080, video="vp9"),
    stream("av1", 1080, video="av01.0.08M.08"),
    dict(stream("uhd", 2160), width=None),
    AUDIO,
]


@pytest.fixture(scope="module")
def ydl():
    with YoutubeDL({"quiet": True, "check_formats": False}) as client:
        yield client


def pick(ydl, fmt, formats):
    ordered = sorted((dict(f) for f in formats), key=FormatSorter(ydl, []).calculate_preference)
    (selected,) = ydl._select_formats(ordered, ydl.build_format_selector(fmt))
    return [f["format_id"] for f in selected.get("requested_formats") or [selected]]


@pytest.mark.parametrize("provider", ["youtube", "other"])
@pytest.mark.parametrize("safe", ["0", "1"])
def test_pi4_prefers_split_avc_over_360p_muxed_and_heavier_formats(
    ydl, monkeypatch, provider, safe
):
    monkeypatch.setenv("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", safe)
    monkeypatch.setenv("RELAYTV_ARM_DEFAULT_QUALITY", "2160")
    fmt = policy.effective_ytdlp_format({"quality_cap": "2160"}, provider=provider, profile=PI4)
    assert pick(ydl, fmt, SPLIT) == ["137", "140"]


@pytest.mark.parametrize(
    "settings,display,arm,expected",
    [
        ({"quality_cap": "720"}, 2160, "1080", "136"),
        ({"ytdlp_format": "best[height<=480]"}, 2160, "1080", "135"),
        ({}, 480, "1080", "135"),
        ({}, 2160, "720", "136"),
    ],
)
def test_pi4_respects_lower_caps(ydl, monkeypatch, settings, display, arm, expected):
    monkeypatch.setenv("RELAYTV_ARM_DEFAULT_QUALITY", arm)
    fmt = policy.effective_ytdlp_format(
        settings, provider="youtube", profile=dict(PI4, display_cap_height=display)
    )
    assert pick(ydl, fmt, SPLIT) == [expected, "140"]


def test_postlive_resolver_handoff_keeps_split_choices(ydl, monkeypatch):
    calls = _patch_resolver_ytdlp_env(
        monkeypatch, "https://example.test/video\nhttps://example.test/audio\npost_live\n"
    )
    monkeypatch.setattr(video_profile, "get_profile", lambda: PI4)
    monkeypatch.setattr(resolver, "_segment_host_prefers_ipv4", lambda urls: False)
    result = resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=e9Ws_48oL30")
    assert result.live_status == "post_live"
    assert result.ytdl_format == calls[0][calls[0].index("-f") + 1]
    video, audio = postlive_relay.split_format_expression(result.ytdl_format)
    assert audio and "+" not in audio
    formats = [stream("60fps", 1080, 60), stream("720", 720, video="vp9"), AUDIO]
    assert pick(ydl, video, formats) == ["720"]
    assert pick(ydl, audio, formats) == ["140"]
    assert pick(ydl, result.ytdl_format, formats) == ["720", "140"]


@pytest.mark.parametrize("provider", ["youtube", "other", "twitch", "tiktok", "bitchute"])
def test_pi4_muxed_fallback_prefers_lower_avc(ydl, provider):
    formats = [
        stream("720", 720, video="h264", audio=AAC),
        stream("vp9", 1080, video="vp9", audio=AAC),
        stream("60fps", 1080, 60, audio=AAC),
        stream("uhd", 2160, audio=AAC),
    ]
    fmt = policy.effective_ytdlp_format({}, provider=provider, profile=PI4)
    assert pick(ydl, fmt, formats) == ["720"]


def test_pi4_rumble_hls_missing_fps_beats_60fps_and_uhd(ydl):
    formats = [
        stream("720", 720, None, protocol="m3u8_native"),
        stream("60fps", 1080, 60, audio=AAC),
        stream("uhd", 2160, None, audio=AAC),
    ]
    fmt = policy.effective_ytdlp_format({}, provider="rumble", profile=PI4)
    assert pick(ydl, fmt, formats) == ["720"]
    formats.append(stream("480", 480, protocol="m3u8_native"))
    assert pick(ydl, fmt, formats) == ["480"]


def test_pi4_prefers_lower_split_avc_over_vp9(ydl):
    formats = [stream("720", 720), stream("vp9", 1080, video="vp9"), AUDIO]
    fmt = policy.effective_ytdlp_format({}, provider="other", profile=PI4)
    assert pick(ydl, fmt, formats) == ["720", "140"]


def test_pi4_bitchute_single_mp4_without_metadata(ydl):
    formats = [{"format_id": "file", "url": "https://example.test/file.mp4", "ext": "mp4"}]
    fmt = policy.effective_ytdlp_format({}, provider="bitchute", profile=PI4)
    assert pick(ydl, fmt, formats) == ["file"]


def test_pi4_twitch_60fps_ladder_prefers_720p60_over_480p30(ydl):
    twitch_60 = [
        stream("160p", 160, 30, audio=AAC, protocol="m3u8_native"),
        stream("360p", 360, 30, audio=AAC, protocol="m3u8_native"),
        stream("480p", 480, 30, audio=AAC, protocol="m3u8_native"),
        stream("720p60", 720, 60, audio=AAC, protocol="m3u8_native"),
        stream("1080p60__source_", 1080, 60, audio=AAC, protocol="m3u8_native"),
    ]
    fmt = policy.effective_ytdlp_format({}, provider="twitch", profile=PI4)
    assert pick(ydl, fmt, twitch_60) == ["720p60"]

    fmt_720 = policy.effective_ytdlp_format({"quality_cap": "720"}, provider="twitch", profile=PI4)
    assert pick(ydl, fmt_720, twitch_60) == ["720p60"]

    fmt_480 = policy.effective_ytdlp_format({"quality_cap": "480"}, provider="twitch", profile=PI4)
    assert pick(ydl, fmt_480, twitch_60) == ["480p"]

    # When 720p30 is available alongside 720p60, still prefer 720p30.
    with_720p30 = [*twitch_60, stream("720p", 720, 30, audio=AAC, protocol="m3u8_native")]
    assert pick(ydl, fmt, with_720p30) == ["720p"]

    # When 1080p30 is available, still prefer 1080p30 over 720p60.
    with_1080p30 = [*with_720p30, stream("1080p", 1080, 30, audio=AAC, protocol="m3u8_native")]
    assert pick(ydl, fmt, with_1080p30) == ["1080p"]

    # Unpartnered stream with only 720p60 source still plays.
    only_720p60 = [stream("720p60", 720, 60, audio=AAC, protocol="m3u8_native")]
    assert pick(ydl, fmt, only_720p60) == ["720p60"]

    # Unpartnered stream with only 1080p60 H.264 source still plays instead of
    # failing format selection (relaytv_pi_hls paces it to 30fps on Pi 4),
    # while 1080p60 VP9/AV1 and 2160p H.264 remain strictly excluded.
    only_1080p60_h264 = [stream("1080p60__source_", 1080, 60, audio=AAC, protocol="m3u8_native")]
    assert pick(ydl, fmt, only_1080p60_h264) == ["1080p60__source_"]
    for rejected in (
        [stream("1080p60_vp9", 1080, 60, video="vp9", audio=AAC, protocol="m3u8_native")],
        [stream("1080p60_av1", 1080, 60, video="av01.0.08M.08", audio=AAC, protocol="m3u8_native")],
        [stream("2160p60_h264", 2160, 60, audio=AAC, protocol="m3u8_native")],
    ):
        assert ydl._select_formats(rejected, ydl.build_format_selector(fmt)) == []


def test_pi5_arm_4k_display_auto_caps_to_arm_default_quality(ydl, monkeypatch):
    monkeypatch.setenv("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", "0")
    pi5_4k = {
        "arch": "aarch64",
        "decode_profile": "arm_safe",
        "pi_generation": 5,
        "display_cap_height": 2160,
        "av1_allowed": True,
        "av1_hwdec": False,
    }
    catalog = [
        stream("137", 1080, 30, video=AVC),
        stream("248", 1080, 30, video="vp9"),
        stream("315", 2160, 60, video="vp9"),
        stream("399", 1080, 30, video="av01.0.08M.08"),
        stream("401", 2160, 60, video="av01.0.12M.08"),
        AUDIO,
    ]
    fmt = policy.effective_ytdlp_format({"quality_mode": "auto_profile"}, provider="youtube", profile=pi5_4k)
    assert pick(ydl, fmt, catalog) == ["248", "140"]
    rumble_catalog = [
        stream("hls-1080", 1080, 30, audio=AAC, protocol="m3u8_native"),
        stream("hls-2160", 2160, 30, audio=AAC, protocol="m3u8_native"),
    ]
    rumble_fmt = policy.effective_ytdlp_format(
        {"quality_mode": "auto_profile"}, provider="rumble", profile=pi5_4k
    )
    assert pick(ydl, rumble_fmt, rumble_catalog) == ["hls-1080"]
    # Explicit user cap still overrides the ARM auto default on Pi 5.
    explicit_fmt = policy.effective_ytdlp_format(
        {"quality_mode": "auto_profile", "quality_cap": "2160"},
        provider="youtube",
        profile=pi5_4k,
    )
    assert pick(ydl, explicit_fmt, catalog) == ["315", "140"]


def test_pi4_env_fallback_and_other_arm_hosts(ydl, monkeypatch):
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    assert pick(ydl, policy.effective_ytdlp_format({}, provider="youtube"), SPLIT) == ["137", "140"]
    for generation in (3, 5):
        fmt = policy.effective_ytdlp_format({}, profile={"pi_generation": generation})
        assert pick(ydl, fmt, SPLIT) == ["18"]
    monkeypatch.delenv("RELAYTV_PI_GENERATION")
    assert pick(
        ydl, policy.effective_ytdlp_format({}, profile={"decode_profile": "arm_safe"}), SPLIT
    ) == ["18"]


def test_pi4_legacy_guard_respects_manual_and_provider_selectors(monkeypatch):
    manual = {"quality_mode": "manual", "ytdlp_format": "bestvideo[height<=1440]+bestaudio"}
    assert policy.effective_ytdlp_format(manual, profile=PI4) == manual["ytdlp_format"]
    monkeypatch.setenv("YTDLP_FORMAT_YOUTUBE", "299+140")
    assert policy.effective_ytdlp_format({}, profile=PI4, provider="youtube") == "299+140"


@pytest.fixture
def offline_resolver(monkeypatch, ydl):
    """Run the resolver's actual -f choices against a UHD-only catalog."""
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr(video_profile, "get_profile", lambda: PI4)
    monkeypatch.setattr(resolver, "build_ytdlp_base_args", lambda: ["yt-dlp", "--no-playlist"])
    monkeypatch.setattr(resolver, "_preferred_js_runtime_spec", lambda: "deno")
    monkeypatch.setattr(resolver.url_boundary, "has_forbidden_resolved_address", lambda host: False)
    calls = []
    formats = [stream("uhd", 2160, 60, audio=AAC)]

    def run(cmd, **kwargs):
        fmt = cmd[cmd.index("-f") + 1] if "-f" in cmd else ""
        calls.append(fmt)
        selected = ydl._select_formats(formats, ydl.build_format_selector(fmt or "bv*+ba/b"))
        if not selected:
            return subprocess.CompletedProcess(
                cmd, 1, "", "ERROR: Requested format is not available"
            )
        return subprocess.CompletedProcess(cmd, 0, selected[0]["url"] + "\n", "")

    monkeypatch.setattr(resolver, "run", run)
    return calls


@pytest.mark.parametrize(
    "url",
    [
        "https://rumble.com/v1abcd-test.html",
        "https://www.twitch.tv/channel",
        "https://www.tiktok.com/@user/video/123",
        "https://www.bitchute.com/video/abc",
        "https://example.test/watch",
    ],
)
def test_pi4_auto_resolution_never_retries_uhd(offline_resolver, url):
    with pytest.raises(resolver.HTTPException, match="Requested format is not available"):
        resolver.resolve_streams_ytdlp(url)
    assert len(offline_resolver) == 1
    assert resolver.get_resolver_runtime_state()["last_outcome_category"] == "format_unavailable"


@pytest.mark.parametrize("progressive", ["0", "1"])
def test_pi4_youtube_strategies_remain_bounded(offline_resolver, monkeypatch, progressive):
    monkeypatch.setattr(video_profile, "get_profile", lambda: dict(PI4, av1_allowed=True))
    monkeypatch.setenv("RELAYTV_YOUTUBE_PROGRESSIVE_FIRST", progressive)
    with pytest.raises(resolver.HTTPException, match="Requested format is not available"):
        resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=e9Ws_48oL30")
    assert len(offline_resolver) > 1
    assert ("+" not in offline_resolver[0]) == (progressive == "1")
    assert any("+" in fmt for fmt in offline_resolver)


@pytest.mark.parametrize("override", ["manual", "provider", "other_arm"])
def test_unrestricted_retries_outside_pi4_auto(offline_resolver, monkeypatch, override):
    if override == "manual":
        settings = {"quality_mode": "manual", "ytdlp_format": "best[height<=480]"}
        monkeypatch.setattr("relaytv_app.state.get_settings", lambda: settings)
    elif override == "provider":
        monkeypatch.setenv("YTDLP_FORMAT_TWITCH", "best[height<=480]")
    else:
        monkeypatch.setattr(video_profile, "get_profile", lambda: {"pi_generation": 5})
        monkeypatch.setattr(policy, "_auto_provider_format", lambda *a, **kw: "best[height<=480]")
        monkeypatch.setenv("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", "0")
    result = resolver.resolve_streams_ytdlp("https://www.twitch.tv/channel")
    assert result.stream == "https://example.test/uhd"
    assert offline_resolver == ["best[height<=480]", "best"]
