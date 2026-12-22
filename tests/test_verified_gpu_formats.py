# SPDX-License-Identifier: GPL-3.0-only
"""Verified desktop hardware-decode results steer automatic stream choices."""
from unittest.mock import MagicMock

import pytest

from relaytv_app import video_profile, ytdlp_format_policy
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


def test_ytdlp_keeps_software_only_codecs_out_of_high_res_picks(ytdlp_env):
    plain = youtube(desktop())
    assert "vp9" not in plain and "av01" not in plain

    vp9 = high_res_pick(youtube(desktop(dict(ALL_TRUE, vp9=False), status="partial")))
    assert "[vcodec!*=vp9][vcodec!*=vp09][height<=2160]" in vp9 and "av01" not in vp9

    av1 = high_res_pick(youtube(desktop(dict(ALL_TRUE, av1=False), status="partial")))
    assert "[vcodec!*=av01][height<=2160]" in av1 and "vp9" not in av1

    both = youtube(desktop(ALL_FALSE, status="failed"))
    assert high_res_pick(both).startswith("bestvideo[vcodec!*=av01][vcodec!*=vp9][vcodec!*=vp09]")
    assert "/bestvideo[height<=1080][fps<=60]+bestaudio/" in both

    no_av1 = youtube(desktop(dict(ALL_TRUE, vp9=False), status="partial", av1_allowed=False))
    assert high_res_pick(no_av1).startswith("bestvideo[vcodec!*=av01][vcodec!*=vp9][vcodec!*=vp09]")
    assert "/bestvideo[vcodec!*=av01][height<=1080][fps<=60]+bestaudio/" in no_av1


def test_ytdlp_unchanged_at_1080p_unknown_pi_and_manual(ytdlp_env, monkeypatch):
    unsupported = desktop(ALL_FALSE, status="failed")
    capped = youtube(unsupported, quality_cap="1080")
    assert capped == youtube(desktop(), quality_cap="1080") and "vp9" not in capped
    assert youtube(desktop(ALL_FALSE, status="pending")) == youtube(desktop())

    pi = dict(PI, av1_allowed=True)
    probed_pi = dict(pi, hardware_decode={"backend": "drm", "status": "partial", "codecs": ALL_FALSE})
    assert youtube(probed_pi) == youtube(pi)

    manual = youtube(unsupported, quality_mode="manual", ytdlp_format="bv*+ba/b")
    assert manual == "bv*+ba/b"
    monkeypatch.setenv("YTDLP_FORMAT_YOUTUBE", "bestvideo+bestaudio")
    assert youtube(unsupported) == "bestvideo+bestaudio"
