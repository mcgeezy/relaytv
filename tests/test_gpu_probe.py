# SPDX-License-Identifier: GPL-3.0-only
"""Focused unit, subprocess, cache, containment, and real-mpv tests for gpu_probe."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from relaytv_app import gpu_probe


def _make_probe_clips(clips_dir: Path) -> Path:
    clips_dir.mkdir(parents=True, exist_ok=True)
    for codec in gpu_probe.CODECS:
        (clips_dir / f"{codec}.mkv").write_bytes(b"\x1a\x45\xdf\xa3probe-" + codec.encode("ascii"))
    return clips_dir


def _install_fake_mpv(bin_dir: Path, script_body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    mpv_path = bin_dir / "mpv"
    mpv_path.write_text("#!/bin/sh\nset -eu\n" + script_body, encoding="utf-8")
    mpv_path.chmod(0o755)
    return mpv_path


def test_vaapi_and_nvdec_cli_contract_display_free_env_and_caching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clips_dir = _make_probe_clips(tmp_path / "clips")
    bin_dir = tmp_path / "bin"
    log_file = tmp_path / "calls.log"
    cache_dir = tmp_path / "cache"

    _install_fake_mpv(
        bin_dir,
        """
if [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
    echo "leaked display env" >&2
    exit 9
fi
has_no_config=0
has_vo_null=0
hwdec_val=""
vaapi_dev=""
last_arg=""
for arg in "$@"; do
    case "$arg" in
        --no-config) has_no_config=1 ;;
        --vo=null) has_vo_null=1 ;;
        --hwdec=*) hwdec_val="${arg#--hwdec=}" ;;
        --vaapi-device=*) vaapi_dev="${arg#--vaapi-device=}" ;;
    esac
    last_arg="$arg"
done
test "$has_no_config" = "1"
test "$has_vo_null" = "1"
clip_name="$(basename "$last_arg")"
printf '%s|%s|%s\\n' "$hwdec_val" "$vaapi_dev" "$clip_name" >> "$PROBE_LOG"
if [ "$clip_name" = "${FAIL_CLIP:-}" ]; then
    echo "Error while decoding frame (hardware decoding)!"
    echo "RELAYTV_GPU_PROBE_PLAY hwdec=no vo=yes w=160"
    echo "RELAYTV_GPU_PROBE_STATUS hwdec=no vo=yes frame=0 tpos=0.000000"
    echo "RELAYTV_GPU_PROBE_STATUS hwdec=no vo=yes frame=1 tpos=0.040000"
    echo "Exiting... (End of file)"
    exit 0
fi
reported="${REPORTED_HWDEC:-$hwdec_val}"
echo "Using hardware decoding ($reported)."
echo "RELAYTV_GPU_PROBE_PLAY hwdec=$reported vo=yes w=160"
echo "RELAYTV_GPU_PROBE_STATUS hwdec=$reported vo=yes frame=0 tpos=0.000000"
echo "RELAYTV_GPU_PROBE_STATUS hwdec=$reported vo=yes frame=1 tpos=0.040000"
echo "Exiting... (End of file)"
""",
    )

    monkeypatch.setattr(gpu_probe, "PROBE_CLIPS_DIR", clips_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PROBE_LOG", str(log_file))
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-9")

    # 1. All 5 codecs pass on VA-API with explicit render_node -> verified, then cached.
    res = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD129",
        fingerprint="fp-intel-v1",
        cache_dir=cache_dir,
    )
    assert res == {
        "backend": "vaapi",
        "status": "verified",
        "codecs": {
            "h264": True,
            "hevc": True,
            "hevc10": True,
            "vp9": True,
            "av1": True,
        },
        "cached": False,
    }
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls == [
        f"vaapi-copy|/dev/dri/renderD129|{codec}.mkv" for codec in gpu_probe.CODECS
    ]

    # Second call hits disk cache without spawning mpv.
    cached_res = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD129",
        fingerprint="fp-intel-v1",
        cache_dir=cache_dir,
    )
    assert cached_res == dict(res, cached=True)
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 5

    # 2. Partial support (AV1 falls back to software) -> partial, cached on repeat.
    log_file.unlink()
    monkeypatch.setenv("FAIL_CLIP", "av1.mkv")
    partial = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-intel-gen95",
        cache_dir=cache_dir,
    )
    assert partial == {
        "backend": "vaapi",
        "status": "partial",
        "codecs": {
            "h264": True,
            "hevc": True,
            "hevc10": True,
            "vp9": True,
            "av1": False,
        },
        "cached": False,
    }
    partial_cached = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-intel-gen95",
        cache_dir=cache_dir,
    )
    assert partial_cached == dict(partial, cached=True)
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 5

    # 3. NVIDIA nvdec-copy omits --vaapi-device and rejects cross-backend hwdec names.
    log_file.unlink()
    monkeypatch.delenv("FAIL_CLIP")
    nv_ok = gpu_probe.verify(
        backend="nvdec",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-nvidia-v1",
        cache_dir=cache_dir,
    )
    assert nv_ok["backend"] == "nvdec"
    assert nv_ok["status"] == "verified"
    assert nv_ok["cached"] is False
    nv_calls = log_file.read_text(encoding="utf-8").splitlines()
    assert nv_calls == [f"nvdec-copy||{codec}.mkv" for codec in gpu_probe.CODECS]

    monkeypatch.setenv("REPORTED_HWDEC", "vaapi-copy")
    nv_mismatch = gpu_probe.verify(
        backend="nvdec",
        render_node="",
        fingerprint="fp-nvidia-mismatch",
        cache_dir=tmp_path / "mismatch_cache",
    )
    assert nv_mismatch["status"] == "failed"
    assert all(val is False for val in nv_mismatch["codecs"].values())


def test_vaapi_device_option_fallback_when_mpv_lacks_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clips_dir = _make_probe_clips(tmp_path / "clips")
    bin_dir = tmp_path / "bin"
    log_file = tmp_path / "calls.log"

    _install_fake_mpv(
        bin_dir,
        """
for arg in "$@"; do
    case "$arg" in
        --vaapi-device=*)
            echo "rejected|$arg" >> "$PROBE_LOG"
            echo "Error parsing option vaapi-device (option not found)"
            echo "Setting commandline option $arg failed."
            echo "Exiting... (Fatal error)"
            exit 1
            ;;
    esac
    last="$arg"
done
echo "ok|$(basename "$last")" >> "$PROBE_LOG"
echo "RELAYTV_GPU_PROBE_PLAY hwdec=vaapi-copy vo=yes w=160"
echo "RELAYTV_GPU_PROBE_STATUS hwdec=vaapi-copy vo=yes frame=1 tpos=0.040000"
echo "Exiting... (End of file)"
""",
    )

    monkeypatch.setattr(gpu_probe, "PROBE_CLIPS_DIR", clips_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PROBE_LOG", str(log_file))

    res = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-no-vaapi-opt",
        cache_dir=tmp_path / "cache",
    )
    assert res["status"] == "verified"
    assert all(res["codecs"].values())
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "rejected|--vaapi-device=/dev/dri/renderD128",
        *[f"ok|{codec}.mkv" for codec in gpu_probe.CODECS],
    ]


def test_rejects_software_midstream_fallback_stalled_frames_and_unplayed_eof(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clips_dir = _make_probe_clips(tmp_path / "clips")
    bin_dir = tmp_path / "bin"
    cache_dir = tmp_path / "cache"

    _install_fake_mpv(
        bin_dir,
        """
for arg in "$@"; do last="$arg"; done
case "$(basename "$last")" in
    h264.mkv)
        # Pure software decode
        echo "RELAYTV_GPU_PROBE_PLAY hwdec=no vo=yes w=160"
        echo "RELAYTV_GPU_PROBE_STATUS hwdec=no vo=yes frame=0 tpos=0.000000"
        echo "RELAYTV_GPU_PROBE_STATUS hwdec=no vo=yes frame=1 tpos=0.040000"
        echo "Exiting... (End of file)"
        ;;
    hevc.mkv)
        # Initializes hwdec on PLAY, then drops to software on STATUS frame 1
        echo "RELAYTV_GPU_PROBE_PLAY hwdec=vaapi-copy vo=yes w=160"
        echo "RELAYTV_GPU_PROBE_STATUS hwdec=vaapi-copy vo=yes frame=0 tpos=0.000000"
        echo "RELAYTV_GPU_PROBE_STATUS hwdec=no vo=yes frame=1 tpos=0.040000"
        echo "Exiting... (End of file)"
        ;;
    hevc10.mkv)
        # Reports hwdec on earlier status, then logs software fallback on final frame
        echo "RELAYTV_GPU_PROBE_PLAY hwdec=vaapi-copy vo=yes w=160"
        echo "RELAYTV_GPU_PROBE_STATUS hwdec=vaapi-copy vo=yes frame=1 tpos=0.040000"
        echo "Falling back to software decoding."
        echo "Exiting... (End of file)"
        ;;
    vp9.mkv)
        # Decoder opened but playback stalled at frame 0 / tpos 0
        echo "RELAYTV_GPU_PROBE_PLAY hwdec=vaapi-copy vo=yes w=160"
        echo "RELAYTV_GPU_PROBE_STATUS hwdec=vaapi-copy vo=yes frame=0 tpos=0.000000"
        echo "Exiting... (End of file)"
        ;;
    av1.mkv)
        # Unconfigured VO / early quit before EOF
        echo "RELAYTV_GPU_PROBE_PLAY hwdec=vaapi-copy vo=no w=(unavailable)"
        echo "RELAYTV_GPU_PROBE_STATUS hwdec=vaapi-copy vo=yes frame=1 tpos=0.040000"
        echo "Exiting... (Quit)"
        ;;
esac
""",
    )

    monkeypatch.setattr(gpu_probe, "PROBE_CLIPS_DIR", clips_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    res = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-all-rejected",
        cache_dir=cache_dir,
    )
    assert res == {
        "backend": "vaapi",
        "status": "failed",
        "codecs": {codec: False for codec in gpu_probe.CODECS},
        "cached": False,
    }
    assert not (cache_dir / gpu_probe.CACHE_FILENAME).exists()


def test_real_subprocess_timeout_is_bounded_and_never_locked_in_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clips_dir = _make_probe_clips(tmp_path / "clips")
    bin_dir = tmp_path / "bin"
    cache_dir = tmp_path / "cache"

    _install_fake_mpv(
        bin_dir,
        """
for arg in "$@"; do last="$arg"; done
if [ "$(basename "$last")" = "${HANG_CLIP:-}" ]; then
    exec sleep 5
fi
echo "RELAYTV_GPU_PROBE_PLAY hwdec=vaapi-copy vo=yes w=160"
echo "RELAYTV_GPU_PROBE_STATUS hwdec=vaapi-copy vo=yes frame=0 tpos=0.000000"
echo "RELAYTV_GPU_PROBE_STATUS hwdec=vaapi-copy vo=yes frame=1 tpos=0.040000"
echo "Exiting... (End of file)"
""",
    )

    monkeypatch.setattr(gpu_probe, "PROBE_CLIPS_DIR", clips_dir)
    monkeypatch.setattr(gpu_probe, "_CLIP_TIMEOUT_SEC", 0.25)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("HANG_CLIP", "av1.mkv")

    started = time.monotonic()
    timed_out = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-transient-timeout",
        cache_dir=cache_dir,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 2.5
    assert timed_out == {
        "backend": "vaapi",
        "status": "partial",
        "codecs": {
            "h264": True,
            "hevc": True,
            "hevc10": True,
            "vp9": True,
            "av1": False,
        },
        "cached": False,
    }
    # Transient timeout must NOT write partial failure to persistent disk cache.
    assert not (cache_dir / gpu_probe.CACHE_FILENAME).exists()

    # Once the transient hang clears, the very same fingerprint re-probes and caches verified.
    monkeypatch.delenv("HANG_CLIP")
    recovered = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-transient-timeout",
        cache_dir=cache_dir,
    )
    assert recovered["status"] == "verified"
    assert recovered["codecs"]["av1"] is True
    assert recovered["cached"] is False
    assert (cache_dir / gpu_probe.CACHE_FILENAME).is_file()

    after_cache = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-transient-timeout",
        cache_dir=cache_dir,
    )
    assert after_cache["status"] == "verified"
    assert after_cache["cached"] is True


def test_cache_validation_corruption_schema_bool_strictness_and_readonly_safety(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clips_dir = _make_probe_clips(tmp_path / "clips")
    bin_dir = tmp_path / "bin"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    cache_file = cache_dir / gpu_probe.CACHE_FILENAME

    _install_fake_mpv(
        bin_dir,
        """
echo "RELAYTV_GPU_PROBE_PLAY hwdec=vaapi-copy vo=yes w=160"
echo "RELAYTV_GPU_PROBE_STATUS hwdec=vaapi-copy vo=yes frame=1 tpos=0.040000"
echo "Exiting... (End of file)"
""",
    )
    monkeypatch.setattr(gpu_probe, "PROBE_CLIPS_DIR", clips_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    valid_codecs = {codec: True for codec in gpu_probe.CODECS}
    invalid_payloads = [
        "{corrupt-json",
        "[]",
        json.dumps(
            {
                "schema_version": True,
                "fingerprint": "fp-1",
                "backend": "vaapi",
                "render_node": "/dev/dri/renderD128",
                "codecs": valid_codecs,
            }
        ),
        json.dumps(
            {
                "schema_version": gpu_probe.SCHEMA_VERSION + 1,
                "fingerprint": "fp-1",
                "backend": "vaapi",
                "render_node": "/dev/dri/renderD128",
                "codecs": valid_codecs,
            }
        ),
        json.dumps(
            {
                "schema_version": gpu_probe.SCHEMA_VERSION,
                "fingerprint": "other-fp",
                "backend": "vaapi",
                "render_node": "/dev/dri/renderD128",
                "codecs": valid_codecs,
            }
        ),
        json.dumps(
            {
                "schema_version": gpu_probe.SCHEMA_VERSION,
                "fingerprint": "fp-1",
                "backend": "vaapi",
                "render_node": "/dev/dri/renderD128",
                "codecs": dict(valid_codecs, h264=1),
            }
        ),
        json.dumps(
            {
                "schema_version": gpu_probe.SCHEMA_VERSION,
                "fingerprint": "fp-1",
                "backend": "vaapi",
                "render_node": "/dev/dri/renderD128",
                "codecs": {codec: False for codec in gpu_probe.CODECS},
            }
        ),
        json.dumps(
            {
                "schema_version": gpu_probe.SCHEMA_VERSION,
                "fingerprint": "fp-1",
                "backend": "vaapi",
                "render_node": "/dev/dri/renderD128",
                "codecs": {"h264": True},
            }
        ),
    ]

    for bad in invalid_payloads:
        cache_file.write_text(bad, encoding="utf-8")
        assert (
            gpu_probe.read_cached(
                backend="vaapi",
                render_node="/dev/dri/renderD128",
                fingerprint="fp-1",
                cache_dir=cache_dir,
            )
            is None
        )

    # Live verify heals corrupt cache atomically with no leftover temp files.
    cache_file.write_text("{broken", encoding="utf-8")
    healed = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-1",
        cache_dir=cache_dir,
    )
    assert healed["status"] == "verified"
    assert healed["cached"] is False
    assert [p.name for p in cache_dir.iterdir()] == [gpu_probe.CACHE_FILENAME]

    # Unwritable cache path (regular file blocking cache_dir mkdir) fails safely.
    blocked_parent = tmp_path / "blocked_file"
    blocked_parent.write_text("not a directory", encoding="utf-8")
    ro_res = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp-readonly",
        cache_dir=blocked_parent / "subcache",
    )
    assert ro_res["status"] == "verified"
    assert ro_res["cached"] is False

    if hasattr(os, "geteuid") and os.geteuid() != 0:
        ro_dir = tmp_path / "ro_cache"
        ro_dir.mkdir()
        ro_dir.chmod(0o555)
        try:
            ro_dir_res = gpu_probe.verify(
                backend="vaapi",
                render_node="/dev/dri/renderD128",
                fingerprint="fp-ro-dir",
                cache_dir=ro_dir,
            )
            assert ro_dir_res["status"] == "verified"
            assert ro_dir_res["cached"] is False
            assert list(ro_dir.iterdir()) == []
        finally:
            ro_dir.chmod(0o755)


def test_local_clip_containment_and_unavailable_inputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clips_dir = _make_probe_clips(tmp_path / "clips")
    outside_clip = tmp_path / "outside.mkv"
    outside_clip.write_bytes(b"\x1a\x45\xdf\xa3outside")

    monkeypatch.setattr(
        gpu_probe.subprocess,
        "run",
        lambda *a, **kw: pytest.fail("mpv must not run on unavailable inputs or escaped clips"),
    )
    monkeypatch.setattr(gpu_probe, "PROBE_CLIPS_DIR", clips_dir)

    # Unsupported / empty backends and malformed render nodes
    for bad_backend, expected_backend in (("", ""), ("drm", "drm"), ("vulkan", "")):
        out = gpu_probe.verify(
            backend=bad_backend,
            render_node="/dev/dri/renderD128",
            fingerprint="fp",
            cache_dir=tmp_path / "cache",
        )
        assert out == {
            "backend": expected_backend,
            "status": "unavailable",
            "codecs": {},
            "cached": False,
        }

    for bad_node in ("renderD128", "/dev/dri/renderD128\n--ao=pcm"):
        out = gpu_probe.verify(
            backend="vaapi",
            render_node=bad_node,
            fingerprint="fp",
            cache_dir=tmp_path / "cache",
        )
        assert out["status"] == "unavailable"
        assert out["codecs"] == {}

    # Symlink inside PROBE_CLIPS_DIR escaping outside the directory is rejected.
    av1_path = clips_dir / "av1.mkv"
    av1_path.unlink()
    av1_path.symlink_to(outside_clip)
    escaped = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp",
        cache_dir=tmp_path / "cache",
    )
    assert escaped == {
        "backend": "vaapi",
        "status": "unavailable",
        "codecs": {},
        "cached": False,
    }

    # Empty 0-byte clip is rejected.
    av1_path.unlink()
    av1_path.write_bytes(b"")
    empty_clip = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/renderD128",
        fingerprint="fp",
        cache_dir=tmp_path / "cache",
    )
    assert empty_clip["status"] == "unavailable"
    assert not (tmp_path / "cache" / gpu_probe.CACHE_FILENAME).exists()


@pytest.mark.skipif(
    shutil.which("mpv") is None or shutil.which("ffmpeg") is None,
    reason="real mpv and ffmpeg binaries required",
)
def test_real_mpv_binary_strips_display_and_rejects_software_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clips_dir = tmp_path / "real_clips"
    clips_dir.mkdir()
    cache_dir = tmp_path / "real_cache"

    encoders: dict[str, list[str]] = {
        "h264": ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"],
        "hevc": [
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-x265-params",
            "pools=none:frame-threads=1:log-level=error",
        ],
        "hevc10": [
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p10le",
            "-x265-params",
            "pools=none:frame-threads=1:log-level=error",
        ],
        "vp9": ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-pix_fmt", "yuv420p"],
        "av1": ["-c:v", "libaom-av1", "-usage", "realtime", "-cpu-used", "8", "-pix_fmt", "yuv420p"],
    }
    for codec, enc_args in encoders.items():
        target = clips_dir / f"{codec}.mkv"
        proc = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x160:r=24",
                "-frames:v",
                "3",
                "-an",
                *enc_args,
                str(target),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 and codec == "av1":
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=160x160:r=24",
                    "-frames:v",
                    "3",
                    "-an",
                    "-c:v",
                    "libsvtav1",
                    "-preset",
                    "12",
                    "-pix_fmt",
                    "yuv420p",
                    str(target),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        if proc.returncode != 0:
            pytest.skip(f"ffmpeg encoder unavailable for {codec}: {proc.stderr.strip()}")

    monkeypatch.setattr(gpu_probe, "PROBE_CLIPS_DIR", clips_dir)
    monkeypatch.setenv("DISPLAY", os.environ.get("DISPLAY") or ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", os.environ.get("WAYLAND_DISPLAY") or "wayland-0")

    # Nonexistent DRM node must NOT fall back to X11/Wayland VA-API and must reject software decode.
    failed = gpu_probe.verify(
        backend="vaapi",
        render_node="/dev/dri/nonexistent_relaytv_probe",
        fingerprint="fp-real-nonexistent",
        cache_dir=cache_dir,
    )
    assert failed == {
        "backend": "vaapi",
        "status": "failed",
        "codecs": {codec: False for codec in gpu_probe.CODECS},
        "cached": False,
    }
    assert not (cache_dir / gpu_probe.CACHE_FILENAME).exists()
