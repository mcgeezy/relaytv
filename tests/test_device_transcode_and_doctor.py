# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from relaytv_app import ytdlp_format_policy
from relaytv_app.integrations import jellyfin_service, plex_service
import test_runtime_matrix


ROOT_DIR = Path(__file__).resolve().parent.parent


def _matrix_row(profile_name: str) -> dict:
    for row in test_runtime_matrix.RUNTIME_PROFILE_MATRIX:
        if row["profile"] == profile_name:
            return row
    raise AssertionError(f"missing matrix row: {profile_name}")


@pytest.mark.parametrize("ambient_pi_gen", ["4", "5"])
@pytest.mark.parametrize(
    ("profile_name", "expected_av1"),
    [
        ("raspi-wayland-native-qt-embed", True),
        ("raspi4-wayland-native-qt-embed", False),
    ],
)
def test_runtime_matrix_clears_ambient_pi_generation(
    monkeypatch: pytest.MonkeyPatch,
    ambient_pi_gen: str,
    profile_name: str,
    expected_av1: bool,
) -> None:
    monkeypatch.setenv("RELAYTV_PI_GENERATION", ambient_pi_gen)
    row = _matrix_row(profile_name)
    assert row["expected"]["av1_allowed"] is expected_av1
    test_runtime_matrix.test_runtime_profile_matrix(monkeypatch, row)


def test_ytdlp_format_policy_av1_hwdec_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ytdlp_format_policy._av1_hwdec({"av1_hwdec": True}) is True
    assert ytdlp_format_policy._av1_hwdec({"av1_hwdec": False}) is False
    assert ytdlp_format_policy._av1_hwdec({"av1_hwdec": None}) is None
    assert ytdlp_format_policy._av1_hwdec({}) is None
    assert ytdlp_format_policy._av1_hwdec(None) is None

    monkeypatch.delenv("YTDLP_FORMAT", raising=False)
    monkeypatch.delenv("YTDLP_FORMAT_YOUTUBE", raising=False)
    monkeypatch.delenv("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", raising=False)

    # 4K display + av1_allowed=True + av1_hwdec=False -> exclude AV1 >1080p,
    # prefer HW VP9/H.264 at 720p-1080p before falling back to software AV1
    fmt_4k_sw_av1 = ytdlp_format_policy.effective_ytdlp_format(
        {"quality_mode": "auto_profile"},
        provider="youtube",
        profile={"display_cap_height": 2160, "av1_allowed": True, "av1_hwdec": False},
    )
    assert fmt_4k_sw_av1 == (
        "(bestvideo[vcodec!*=av01][height>=1080][height<=2160][fps<=?60]"
        "/bestvideo[vcodec!*=av01][height>=720][height<=1080][fps<=?60]"
        "/bestvideo[height>=720][height<=1080][fps<=?60]"
        "/bestvideo[vcodec!*=av01][height<=1080][fps<=?60]"
        "/bestvideo[height<=1080][fps<=?60])+bestaudio"
        "/best[vcodec!*=av01][height>=1080][height<=2160][fps<=?60]"
        "/best[vcodec!*=av01][height>=720][height<=1080][fps<=?60]"
        "/best[height>=720][height<=1080][fps<=?60]"
        "/best[vcodec!*=av01][height<=1080][fps<=?60]"
        "/best[height<=1080][fps<=?60]/best[height<=2160]/best"
    )

    # 1080p display + av1_allowed=True + av1_hwdec=False -> prefer non-AV1 (HW VP9/H.264)
    # at >=720p, keep HD AV1 above SD H.264, and preserve AV1 fallback
    fmt_1080_sw_av1 = ytdlp_format_policy.effective_ytdlp_format(
        {"quality_mode": "auto_profile"},
        provider="youtube",
        profile={"display_cap_height": 1080, "av1_allowed": True, "av1_hwdec": False},
    )
    assert fmt_1080_sw_av1 == (
        "(bestvideo[vcodec!*=av01][height>=720][height<=1080][fps<=?60]"
        "/bestvideo[height>=720][height<=1080][fps<=?60]"
        "/bestvideo[vcodec!*=av01][height<=1080][fps<=?60]"
        "/bestvideo[height<=1080][fps<=?60])+bestaudio"
        "/best[vcodec!*=av01][height>=720][height<=1080][fps<=?60]"
        "/best[height>=720][height<=1080][fps<=?60]"
        "/best[vcodec!*=av01][height<=1080][fps<=?60]"
        "/best[height<=1080][fps<=?60]/best[height<=1080]/best"
    )

    # 4K display + av1_allowed=True + av1_hwdec=True -> allow 4K AV1 directly
    fmt_4k_hw_av1 = ytdlp_format_policy.effective_ytdlp_format(
        {"quality_mode": "auto_profile"},
        provider="youtube",
        profile={"display_cap_height": 2160, "av1_allowed": True, "av1_hwdec": True},
    )
    assert fmt_4k_hw_av1 == "bestvideo[height<=2160][fps<=60]+bestaudio/best[height<=2160]/best"

    # Backward-compatible profile omitting av1_hwdec -> unchanged behavior
    fmt_4k_legacy = ytdlp_format_policy.effective_ytdlp_format(
        {"quality_mode": "auto_profile"},
        provider="youtube",
        profile={"display_cap_height": 2160, "av1_allowed": True},
    )
    assert fmt_4k_legacy == "bestvideo[height<=2160][fps<=60]+bestaudio/best[height<=2160]/best"


def _plex_transcode_check(
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile: dict,
    codec: str,
    height: int,
    bit_depth: int = 8,
    bitrate_bps: int = 10_000_000,
) -> bool:
    monkeypatch.setattr(plex_service.video_profile, "get_profile", lambda: dict(profile))
    media = {
        "videoCodec": codec,
        "height": height,
        "bitrate": bitrate_bps // 1000,
    }
    part = {
        "Stream": [
            {
                "streamType": 1,
                "codec": codec,
                "height": height,
                "bitDepth": bit_depth,
                "bitrate": bitrate_bps // 1000,
            }
        ]
    }
    return plex_service.PlexCatalogService._profile_requires_transcode(media, part)


def _jf_transcode_check(
    *,
    profile: dict,
    codec: str,
    height: int,
    bit_depth: int = 8,
    bitrate_bps: int = 10_000_000,
) -> tuple[bool, str]:
    return jellyfin_service.auto_prefers_transcode(
        item_detail={
            "video_codec": codec,
            "video_height": height,
            "video_bit_depth": bit_depth,
            "video_bitrate": bitrate_bps,
        },
        profile=profile,
    )


def test_jellyfin_and_plex_transcode_policy_pi5(monkeypatch: pytest.MonkeyPatch) -> None:
    pi5_profile = {
        "decode_profile": "arm_safe",
        "pi_generation": 5,
        "av1_allowed": True,
        "av1_hwdec": False,
        "display_cap_height": 2160,
    }

    # 1080p 10-bit HEVC and 1080p AV1 direct-play on Pi 5
    assert _jf_transcode_check(profile=pi5_profile, codec="hevc", height=1080, bit_depth=10) == (
        False,
        "direct_ok",
    )
    assert (
        _plex_transcode_check(
            monkeypatch, profile=pi5_profile, codec="hevc", height=1080, bit_depth=10
        )
        is False
    )

    assert _jf_transcode_check(profile=pi5_profile, codec="av1", height=1080, bit_depth=10) == (
        False,
        "direct_ok",
    )
    assert (
        _plex_transcode_check(
            monkeypatch, profile=pi5_profile, codec="av1", height=1080, bit_depth=10
        )
        is False
    )

    # 2160p HEVC and 2160p AV1 transcode on Pi 5
    assert _jf_transcode_check(profile=pi5_profile, codec="hevc", height=2160, bit_depth=10) == (
        True,
        "software_decode_high_cost",
    )
    assert (
        _plex_transcode_check(
            monkeypatch, profile=pi5_profile, codec="hevc", height=2160, bit_depth=10
        )
        is True
    )

    assert _jf_transcode_check(profile=pi5_profile, codec="av1", height=2160, bit_depth=8) == (
        True,
        "av1_software_high_res",
    )
    assert (
        _plex_transcode_check(
            monkeypatch, profile=pi5_profile, codec="av1", height=2160, bit_depth=8
        )
        is True
    )


def test_jellyfin_and_plex_transcode_policy_pi4(monkeypatch: pytest.MonkeyPatch) -> None:
    pi4_profile = {
        "decode_profile": "arm_safe",
        "pi_generation": 4,
        "av1_allowed": False,
        "av1_hwdec": False,
        "display_cap_height": 1080,
    }

    # 1080p HEVC and 720p AV1 transcode on Pi 4
    assert _jf_transcode_check(profile=pi4_profile, codec="hevc", height=1080, bit_depth=8) == (
        True,
        "software_decode_high_cost",
    )
    assert (
        _plex_transcode_check(
            monkeypatch, profile=pi4_profile, codec="hevc", height=1080, bit_depth=8
        )
        is True
    )

    assert _jf_transcode_check(profile=pi4_profile, codec="av1", height=720, bit_depth=8) == (
        True,
        "av1_not_allowed",
    )
    assert (
        _plex_transcode_check(
            monkeypatch, profile=pi4_profile, codec="av1", height=720, bit_depth=8
        )
        is True
    )

    # 1080p 8-bit H.264 direct-plays on Pi 4
    assert _jf_transcode_check(profile=pi4_profile, codec="h264", height=1080, bit_depth=8) == (
        False,
        "direct_ok",
    )
    assert (
        _plex_transcode_check(
            monkeypatch, profile=pi4_profile, codec="h264", height=1080, bit_depth=8
        )
        is False
    )


def test_jellyfin_and_plex_transcode_policy_pre_gen12_intel_and_amd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pre_gen12_intel = {
        "decode_profile": "intel_amd64_qsv",
        "av1_allowed": True,
        "av1_hwdec": False,
        "display_cap_height": 2160,
    }

    assert _jf_transcode_check(profile=pre_gen12_intel, codec="av1", height=1080) == (
        False,
        "direct_ok",
    )
    assert (
        _plex_transcode_check(monkeypatch, profile=pre_gen12_intel, codec="av1", height=1080)
        is False
    )

    assert _jf_transcode_check(
        profile=pre_gen12_intel, codec="hevc", height=2160, bit_depth=10
    ) == (False, "direct_ok")
    assert (
        _plex_transcode_check(
            monkeypatch, profile=pre_gen12_intel, codec="hevc", height=2160, bit_depth=10
        )
        is False
    )

    assert _jf_transcode_check(profile=pre_gen12_intel, codec="av1", height=2160) == (
        True,
        "av1_software_high_res",
    )
    assert (
        _plex_transcode_check(monkeypatch, profile=pre_gen12_intel, codec="av1", height=2160)
        is True
    )

    # Legacy mock profile omitting av1_hwdec keeps 4K AV1 direct-play
    legacy_intel = {
        "decode_profile": "intel_amd64_qsv",
        "av1_allowed": True,
        "display_cap_height": 2160,
    }
    assert _jf_transcode_check(profile=legacy_intel, codec="av1", height=2160) == (
        False,
        "direct_ok",
    )
    assert (
        _plex_transcode_check(monkeypatch, profile=legacy_intel, codec="av1", height=2160)
        is False
    )

    amd_vaapi = {
        "decode_profile": "vaapi_generic",
        "vaapi_hevc_10bit": True,
        "av1_allowed": True,
        "av1_hwdec": True,
        "display_cap_height": 2160,
    }
    assert _jf_transcode_check(profile=amd_vaapi, codec="hevc", height=2160, bit_depth=10) == (
        False,
        "direct_ok",
    )
    assert (
        _plex_transcode_check(
            monkeypatch, profile=amd_vaapi, codec="hevc", height=2160, bit_depth=10
        )
        is False
    )
    assert _jf_transcode_check(profile=amd_vaapi, codec="av1", height=2160) == (
        False,
        "direct_ok",
    )
    assert (
        _plex_transcode_check(monkeypatch, profile=amd_vaapi, codec="av1", height=2160) is False
    )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("Raspberry Pi 500 Rev 1.0", "5"),
        ("Raspberry Pi Compute Module 5 Rev 1.0", "5"),
        ("Raspberry Pi 400 Rev 1.0", "4"),
        ("Raspberry Pi 4 Model B", "4"),
    ],
)
def test_install_detect_pi_generation_models(model: str, expected: str) -> None:
    install_text = (ROOT_DIR / "scripts" / "install.sh").read_text(encoding="utf-8")
    match = re.search(r"^detect_pi_generation\(\) \{.*?^\}", install_text, flags=re.M | re.S)
    assert match is not None, "detect_pi_generation() not found in scripts/install.sh"
    script = f"{match.group(0)}\ndetect_pi_generation \"$1\"\n"
    proc = subprocess.run(
        ["bash", "-c", script, "bash", model],
        text=True,
        capture_output=True,
        check=True,
    )
    assert proc.stdout.strip() == expected


def test_doctor_script_with_mocked_tools_and_token_redaction(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    doctor_dst = scripts_dir / "doctor.sh"
    doctor_dst.write_text((ROOT_DIR / "scripts" / "doctor.sh").read_text(encoding="utf-8"), encoding="utf-8")
    doctor_dst.chmod(0o755)

    secret_token = "relaytv-secret-test-token-98765"
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        f"RELAYTV_PORT=8799\nRELAYTV_API_TOKEN={secret_token}\n",
        encoding="utf-8",
    )
    dotenv.chmod(0o600)

    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()

    mock_curl = mock_bin / "curl"
    mock_curl.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
args="$*"
if [[ "$args" == *"{secret_token}"* ]]; then
  echo "token leaked onto curl CLI argv!" >&2
  exit 99
fi
if [[ "$args" == *"/runtime/capabilities"* ]]; then
  if [[ "$args" != *"-K -"* ]]; then
    echo "expected -K - stdin config" >&2
    exit 21
  fi
  stdin_cfg="$(cat)"
  if [[ "$stdin_cfg" != *"Authorization: Bearer {secret_token}"* ]]; then
    echo "missing auth header on stdin" >&2
    exit 22
  fi
  printf '%s\\n' '{{"decode_profile":"intel_amd64_qsv","av1_allowed":true,"video_profile":{{"av1_hwdec":false,"hardware_decode":{{"backend":"vaapi","status":"partial","cached":true,"codecs":{{"h264":true,"av1":false}}}}}},"hwdec_current":"qsv"}}'
  exit 0
fi
if [[ "$args" == *"-w %{{http_code}}"* ]]; then
  printf "200"
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    mock_curl.chmod(0o755)

    mock_docker = mock_bin / "docker"
    mock_docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  --version) echo "Docker version 27.0.0" ;;
  info) exit 0 ;;
  compose)
    if [[ "${2:-}" == "version" ]]; then
      echo "Docker Compose version v2.27.0"
    fi
    exit 0
    ;;
  ps) echo "  relaytv	Up 1 hour	" ;;
  inspect) echo "false" ;;
  *) exit 0 ;;
esac
""",
        encoding="utf-8",
    )
    mock_docker.chmod(0o755)

    py_dir = str(Path(sys.executable).parent)
    env = dict(os.environ)
    env["PATH"] = f"{mock_bin}:{py_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    env.pop("RELAYTV_API_TOKEN", None)
    env.pop("RELAYTV_PORT", None)
    env["RELAYTV_BASE"] = "http://127.0.0.1:8799"

    proc = subprocess.run(
        ["bash", str(doctor_dst)],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )

    combined = proc.stdout + proc.stderr
    assert secret_token not in combined
    assert "RELAYTV_API_TOKEN=<redacted>" in proc.stdout
    assert "decode_profile:          intel_amd64_qsv" in proc.stdout
    assert "av1_allowed:             True" in proc.stdout
    assert "av1_hwdec:               False" in proc.stdout
    assert "hwdec_current:           qsv" in proc.stdout
    assert "vaapi partial (cached)" in proc.stdout
    assert "verified_codecs:         h264" in proc.stdout
    assert "unverified_codecs:       av1" in proc.stdout


def test_amd_vaapi_bypasses_jellyfin_native_auto_transcode_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app.integrations import jellyfin_service

    monkeypatch.delenv("RELAYTV_JELLYFIN_NATIVE_AUTO_TRANSCODE", raising=False)
    monkeypatch.setattr(jellyfin_service.player, "native_qt_runtime_active", lambda: True)

    amd_profile = {
        "decode_profile": "vaapi_generic",
        "gpu_vendor": "amd",
        "vaapi_hevc_10bit": True,
        "av1_allowed": True,
        "av1_hwdec": True,
    }
    assert jellyfin_service.native_auto_transcode_guard_active(profile=amd_profile) is False

    # Unverified generic vaapi_generic (non-AMD, no verified 10-bit HEVC) stays conservative.
    unverified_vaapi = {"decode_profile": "vaapi_generic"}
    assert jellyfin_service.native_auto_transcode_guard_active(profile=unverified_vaapi) is True
