# SPDX-License-Identifier: GPL-3.0-only
import os
from pathlib import Path
import subprocess

import pytest

from relaytv_app import container_entrypoint as entry, video_profile
from relaytv_app.integrations import browse_service, jellyfin_receiver, jellyfin_service


@pytest.fixture
def pi_env(monkeypatch, tmp_path):
    monkeypatch.setattr(entry, "_PI_FFMPEG", tmp_path)
    monkeypatch.setattr(entry, "_host_model", lambda: "Raspberry Pi 4 Model B")
    monkeypatch.setattr(
        entry.host_topology, "probe_gpu_topology", lambda: {"v4l2_decoders": ["rpi-hevc-dec"]}
    )
    # Exercise the child environment, command line, exit code and software fallback.
    mpv = tmp_path / "mpv"
    mpv.write_text("""#!/bin/sh
set -eu
for arg do :; done
echo "$arg" >> "$ROOT/calls"
test "$LD_LIBRARY_PATH" = "$ROOT/lib:/other"
test "$PATH" = "$ROOT/bin:$ROOT"
case "$*" in *--hwdec=drm-copy*) ;; *) exit 2 ;; esac
if [ "$arg" = "$ROOT/$FAIL.hevc" ]; then
    echo decoder=no
else
    echo decoder=drm-copy
fi
exit "$EXIT"
""")
    mpv.chmod(0o755)
    return {
        "PATH": str(tmp_path),
        "LD_LIBRARY_PATH": "/other",
        "ROOT": str(tmp_path),
        "FAIL": "",
        "EXIT": "0",
        "_RELAYTV_PI_HEVC_VERIFIED": "1",
    }


def test_pi_startup_decodes_both_profiles_before_switching(pi_env, tmp_path, monkeypatch):
    entry._activate_pi_ffmpeg(pi_env)
    assert [Path(arg).name for arg in (tmp_path / "calls").read_text().splitlines()] == [
        "8.hevc",
        "10.hevc",
    ]
    assert pi_env["LD_LIBRARY_PATH"] == f"{tmp_path}/lib:/other"
    assert pi_env["PATH"] == f"{tmp_path}/bin:{tmp_path}"
    monkeypatch.setenv("_RELAYTV_PI_HEVC_VERIFIED", pi_env["_RELAYTV_PI_HEVC_VERIFIED"])
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    profile = video_profile._build_profile()
    assert profile["pi_hevc_verified"]
    assert profile["hardware_decode"] == {
        "backend": "drm", "status": "verified", "codecs": {"hevc": True, "hevc10": True}, "cached": False
    }
    monkeypatch.delenv("_RELAYTV_PI_HEVC_VERIFIED")
    assert not video_profile._build_profile()["pi_hevc_verified"]


@pytest.mark.parametrize(
    "override",
    [
        {"FAIL": "8"},
        {"FAIL": "10"},
        {"EXIT": "1"},
        {"RELAYTV_MPV_HWDEC": "no"},
        {"RELAYTV_QT_SHELL_MPV_ARGS": "--hwdec=no"},
        {"MPV_ARGS": "--hwdec-codecs=h264"},
        {"RELAYTV_HOST_PROFILE": "arm"},
        {"RELAYTV_PI_GENERATION": "5"},
    ],
)
def test_pi_fallback_keeps_library_and_binary_paths(pi_env, override):
    pi_env.update(override)
    original = dict(pi_env)
    original.pop("_RELAYTV_PI_HEVC_VERIFIED")
    entry._activate_pi_ffmpeg(pi_env)
    assert pi_env == original


def test_pi_missing_decoder_or_timeout_keeps_stock_paths(pi_env, monkeypatch, tmp_path):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    entry._activate_pi_ffmpeg(pi_env)
    assert "_RELAYTV_PI_HEVC_VERIFIED" not in pi_env
    assert pi_env["PATH"] == os.fspath(tmp_path)
    monkeypatch.setattr(
        entry.host_topology,
        "probe_gpu_topology",
        lambda: {"v4l2_decoders": ["bcm2835-codec-decode"]},
    )
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected probe"))
    entry._activate_pi_ffmpeg(pi_env)


PI = {"decode_profile": "arm_safe", "pi_generation": 4, "pi_hevc_verified": True}
MAIN = {
    "video_codec": "hevc",
    "video_width": 1920,
    "video_height": 1080,
    "video_fps": 23.976,
    "video_profile": "Main",
    "video_bit_depth": 8,
    "video_bitrate": 2_000_000,
    "video_range": "SDR",
}
MAIN10 = dict(MAIN, video_codec="h265", video_bit_depth=10, video_profile="Main 10")


@pytest.mark.parametrize(
    "change",
    [
        {"video_range": ""},
        {"video_range_type": "HDR10"},
        {"dv_profile": 8},
        {"video_bit_depth": 12},
        {"video_profile": "Main 4:4:4"},
        {"video_width": 2048},
        {"video_height": 2160},
        {"video_width": None},
        {"video_bitrate": 25_000_001},
        {"video_bitrate": None},
        {"video_fps": 60},
        {"video_fps": None},
        {"video_codec": "vp9"},
    ],
)
def test_verified_pi_hevc_requires_supported_stream(change):
    check = jellyfin_service.auto_prefers_transcode
    assert check(item_detail=MAIN10, profile=PI) == (False, "direct_ok")
    assert check(item_detail=MAIN10 | change, profile=PI)[0]


def test_verified_pi_hevc_obeys_display_limit_and_requires_probe():
    check = jellyfin_service.auto_prefers_transcode
    for detail in (MAIN, MAIN10):
        assert check(item_detail=detail, profile=PI) == (False, "direct_ok")
        assert check(item_detail=detail, profile=dict(PI, display_cap_height=720)) == (
            True,
            "exceeds_display_cap",
        )
        assert check(item_detail=detail, profile=dict(PI, pi_hevc_verified=False))[0]


def test_pi_jellyfin_uses_selected_source_and_preserves_subtitle_rules(monkeypatch):
    sdr = dict(
        MAIN10,
        id="sdr",
        video_range_type="SDR",
        dv_profile=None,
        subtitle_streams=[{"index": 2, "codec": "pgssub"}],
    )
    hdr = dict(MAIN, id="hdr", video_range="HDR", video_range_type="DV", dv_profile=5)
    detail = dict(hdr, media_sources=[hdr, sdr])
    monkeypatch.setattr(video_profile, "get_profile", lambda: PI)
    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", lambda *a, **kw: detail)
    monkeypatch.setattr(jellyfin_receiver, "resolve_playback_url", lambda *a, **kw: {"url": "hls"})
    monkeypatch.setattr(
        browse_service, "_resolve_custom_jf_auth", lambda server: ("http://example.test", "", "")
    )
    assert (
        jellyfin_receiver._project_item_media_source(detail, media_source_id="sdr")["dv_profile"]
        is None
    )
    opts = dict(item_id="id", media_source_id="sdr", settings={"jellyfin_playback_mode": "auto"})
    assert (
        browse_service._resolve_custom_jf_playback_url({}, detail=detail, **opts)["mode"]
        == "direct"
    )
    opts.update(source_url="source", server_url="", api_key="")
    select = jellyfin_service.select_playback_url
    assert select(**opts)["mode"] == "direct"
    assert select(**opts, subtitle_stream_index="2")["reason"] == "image_subtitle_burn_in"
    assert select(**dict(opts, media_source_id="hdr"))["reason"] == "hdr_unsupported"
    assert (
        select(**dict(opts, settings={"jellyfin_playback_mode": "transcode"}))["mode"]
        == "transcode"
    )
