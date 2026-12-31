# SPDX-License-Identifier: GPL-3.0-only
"""Use real mpv track selection, including FFmpeg's audio program pairing."""

import shutil
import subprocess
import time

import pytest

from relaytv_app import player, video_profile


@pytest.fixture(autouse=True)
def isolated_display_profile():
    video_profile.reset_cache_for_tests()
    yield
    video_profile.reset_cache_for_tests()


@pytest.mark.parametrize("generation", ["3", "4", "5"])
def test_pi_hls_classic_launch(monkeypatch, generation, tmp_path):
    monkeypatch.setenv("RELAYTV_PI_GENERATION", generation)
    monkeypatch.setenv("MPV_LOG_FILE", str(tmp_path / "mpv.log"))
    monkeypatch.setattr(player.state, "get_settings", lambda: {"quality_cap": "720"})
    args = player._build_mpv_args("https://example.org/master.m3u8", None, "drm")
    assert any(arg.endswith("relaytv_pi_hls.lua") for arg in args) == (generation == "4")
    assert any(arg.endswith("relaytv_pi_hls-height=720") for arg in args) == (generation == "4")


@pytest.fixture(scope="module")
def hls_master(tmp_path_factory):
    if not shutil.which("mpv") or not shutil.which("ffmpeg"):
        pytest.skip("requires mpv and ffmpeg")
    directory = tmp_path_factory.mktemp("pi-hls")
    master = directory / "master.m3u8"
    variants = ["#EXTM3U"]
    for height, fps, bandwidth in [(360, 30, 600000), (720, 30, 2000000), (1080, 60, 5000000)]:
        size = f"{height * 16 // 9}x{height}"
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=size={size}:rate={fps}:d=1",
                "-f",
                "lavfi",
                "-i",
                "sine=d=1",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-threads",
                "2",
                "-c:a",
                "aac",
                "-f",
                "hls",
                f"{height}.m3u8",
            ],
            cwd=directory,
            timeout=20,
            check=True,
        )
        variants += [
            f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={size},FRAME-RATE={fps}",
            f"{height}.m3u8",
        ]
    master.write_text("\n".join(variants) + "\n")
    return master


@pytest.mark.parametrize(
    "cap,explicit,expected",
    [
        ("1080", [], "2:2"),
        ("480", [], "1:1"),
        (None, [], "1:1"),
        ("1080", ["--vid=3"], "3:3"),
        ("1080", ["--hls-bitrate=min"], "1:1"),
    ],
)
def test_pi_hls_pairs_video_and_audio(hls_master, monkeypatch, cap, explicit, expected):
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    monkeypatch.delenv("RELAYTV_DISPLAY_CAP_HEIGHT", raising=False)
    settings = {"quality_cap": cap} if cap else {"drm_mode": "854x480@59.94"}
    options = player._pi_hls_options(settings)
    result = subprocess.run(
        [
            "mpv",
            "--no-config",
            "--load-scripts=no",
            "--vo=null",
            "--ao=null",
            "--frames=3",
            "--term-playing-msg=chosen=${=vid}:${=aid}",
            *options,
            *explicit,
            str(hls_master),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert f"chosen={expected}" in result.stdout.splitlines()


def test_pi_hls_prefers_720p60_over_480p30_when_no_720p30_exists(tmp_path, monkeypatch):
    if not shutil.which("mpv") or not shutil.which("ffmpeg"):
        pytest.skip("requires mpv and ffmpeg")
    master = tmp_path / "twitch_like.m3u8"
    variants = ["#EXTM3U"]
    for width, height, fps, bandwidth in [
        (852, 480, 30, 1400000),
        (1280, 720, 60, 3400000),
        (1920, 1080, 60, 6800000),
    ]:
        size = f"{width}x{height}"
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=size={size}:rate={fps}:d=1",
                "-f",
                "lavfi",
                "-i",
                "sine=d=1",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-threads",
                "2",
                "-c:a",
                "aac",
                "-f",
                "hls",
                f"{height}.m3u8",
            ],
            cwd=tmp_path,
            timeout=20,
            check=True,
        )
        variants += [
            f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={size},FRAME-RATE={fps}",
            f"{height}.m3u8",
        ]
    master.write_text("\n".join(variants) + "\n")

    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    monkeypatch.delenv("RELAYTV_DISPLAY_CAP_HEIGHT", raising=False)
    for cap, expected, expect_fps_cap in [("1080", "2:2", True), ("480", "1:1", False)]:
        options = player._pi_hls_options({"quality_cap": cap})
        result = subprocess.run(
            [
                "mpv",
                "--no-config",
                "--load-scripts=no",
                "--vo=null",
                "--ao=null",
                "--frames=3",
                "--term-playing-msg=chosen=${=vid}:${=aid} vf=${=vf}",
                *options,
                str(master),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        line = next(
            (ln for ln in result.stdout.splitlines() if ln.startswith(f"chosen={expected} ")),
            "",
        )
        assert line, result.stdout
        assert ("relaytv_pi_fps" in line) == expect_fps_cap

    # Consecutive playlist loads in a single mpv instance: 60fps stream applies
    # @relaytv_pi_fps and transitioning to a 30fps stream clears the filter.
    options = player._pi_hls_options({"quality_cap": "1080"})
    seq = subprocess.run(
        [
            "mpv",
            "--no-config",
            "--load-scripts=no",
            "--vo=null",
            "--ao=null",
            "--frames=3",
            "--term-playing-msg=seq=${filename} vf=${=vf}",
            *options,
            str(tmp_path / "720.m3u8"),
            str(tmp_path / "480.m3u8"),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    seq_lines = [ln for ln in seq.stdout.splitlines() if ln.startswith("seq=")]
    assert len(seq_lines) == 2, seq.stdout
    assert "720.m3u8" in seq_lines[0] and "relaytv_pi_fps" in seq_lines[0]
    assert "480.m3u8" in seq_lines[1] and "relaytv_pi_fps" not in seq_lines[1]


def test_embedded_hls_cap_changes_without_restarting(hls_master, monkeypatch, tmp_path):
    import ctypes.util

    from relaytv_app.qt_shell_engine import LibMpvEngine

    if not ctypes.util.find_library("mpv"):
        pytest.skip("requires libmpv")
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    monkeypatch.setenv("RELAYTV_MODE", "wayland")
    args = player._pi_hls_options({"quality_cap": "480"})
    engine = LibMpvEngine(log_file=str(tmp_path / "mpv.log"), extra_args=[*args, "--ao=null"])
    # Exercise real libmpv option parsing and stream loads without a display.
    set_option = engine._set_opt
    monkeypatch.setattr(engine, "_set_opt", lambda k, v: set_option(k, "null" if k == "vo" else v))
    try:
        engine.start(
            stream="",
            audio=None,
            start_pos=None,
            ipc_path=None,
            audio_device=None,
            sub_lang=None,
            volume=None,
            ytdl_enabled=True,
            ytdl_path="yt-dlp",
            ytdl_format=None,
            ytdl_raw_options=None,
            user_agent=None,
            referrer=None,
        )
        for height, expected in [(None, 360), (1080, 720), (144, 360)]:
            options = {"pi_hls_height": height} if height else {}
            engine.load_stream(str(hls_master), options=options, pause=True)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if engine._get_property_string("height") == str(expected):
                    break
                time.sleep(0.03)
            assert engine._get_property_string("height") == str(expected)
            assert engine._get_property_string("aid") == engine._get_property_string("vid")
    finally:
        engine.terminate()


def test_subprocess_hls_first_load_uses_current_cap(hls_master, monkeypatch, tmp_path):
    from relaytv_app.qt_shell_engine import SubprocessMpvEngine

    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    args = player._pi_hls_options({"quality_cap": "1080"})
    engine = SubprocessMpvEngine(
        ipc_path=str(tmp_path / "ipc"),
        log_file=str(tmp_path / "mpv.log"),
        extra_args=[*args, "--vo=null", "--ao=null", "--no-config"],
        machine="aarch64",
        spawn_settle_sec=0,
    )
    try:
        engine.load_stream(str(hls_master), options={"pi_hls_height": 480}, pause=True)
        # mpv starts listening before FFmpeg finishes opening the playlist.
        # Check the first available tracks, even when they are the wrong ones.
        deadline = time.monotonic() + 3
        while True:
            props = engine.get_props(["height", "aid"])
            if props.get("height") is not None and props.get("aid") is not None:
                break
            assert time.monotonic() < deadline, props
            time.sleep(0.03)
        assert props["height"] == 360
        assert props["aid"] == 1
    finally:
        engine.terminate()


def test_pi_hls_uses_published_cap_and_current_mode_without_discovery(monkeypatch):
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    monkeypatch.delenv("RELAYTV_DISPLAY_CAP_HEIGHT", raising=False)
    monkeypatch.delenv("RELAYTV_ARM_DEFAULT_QUALITY", raising=False)
    monkeypatch.setattr(player.state, "get_settings", lambda: {})
    monkeypatch.setattr(
        video_profile,
        "_build_profile",
        lambda **kw: {"display_cap_height": 576, "display_cap_source": "drm"},
    )
    video_profile.get_profile(force_refresh=True)
    monkeypatch.setattr(
        video_profile, "_build_profile", lambda **kw: pytest.fail("probed while loading")
    )
    assert player._pi_hls_height({"quality_cap": "1080"}) == 576
    assert player._pi_hls_height({"quality_cap": "360"}) == 360
    assert player._pi_hls_height({"drm_connector": "DP-2", "quality_cap": "1080"}) == 1080
    assert player._pi_hls_height({"drm_mode": "1280x720", "quality_cap": "1080"}) == 720
    monkeypatch.setenv("RELAYTV_DISPLAY_CAP_HEIGHT", "480")
    assert player._pi_hls_height({"drm_mode": "1280x720", "quality_cap": "1080"}) == 480
