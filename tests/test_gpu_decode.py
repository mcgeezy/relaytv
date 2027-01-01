# SPDX-License-Identifier: GPL-3.0-only
"""Verify startup, public profile and player integration without a display."""

import os
import shlex

import pytest

from relaytv_app import gpu_decode, gpu_probe, player, state, video_profile as vp


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    for key in (
        "MPV_ARGS",
        "MPV_EXTRA_ARGS",
        "RELAYTV_QT_SHELL_MPV_ARGS",
        "RELAYTV_QT_EXTERNAL_MPV_ARGS",
        "RELAYTV_MPV_HWDEC",
    ):
        monkeypatch.delenv(key, raising=False)
    topology = {
        "gpu_vendor": "amd",
        "gpu_devices": [
            {"device_id": "0x164e", "vendor": "amd", "render_node": "/dev/dri/renderD129"}
        ],
        "render_nodes": ["/dev/dri/renderD128", "/dev/dri/renderD129"],
    }
    calls = []

    def verify(**kwargs):
        calls.append(kwargs)
        return {
            "backend": kwargs["backend"],
            "status": "partial",
            "cached": False,
            "codecs": {
                "h264": True,
                "hevc": False,
                "hevc10": True,
                "vp9": False,
                "av1": kwargs["backend"] == "vaapi",
            },
        }

    monkeypatch.setattr(gpu_probe, "verify", verify)
    monkeypatch.setattr(gpu_decode, "_result", None)
    monkeypatch.setattr(gpu_decode, "_driver_identity", lambda backend: ["version1"])
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(vp.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(vp.host_topology, "probe_gpu_topology", lambda: topology)
    monkeypatch.setattr(vp.devices, "list_drm_connectors", lambda: [])
    monkeypatch.setattr(vp, "_ffmpeg_decoders", lambda: {"av1_cuvid", "libdav1d"})
    monkeypatch.setattr(vp, "_ffmpeg_hwaccels", lambda: ["vaapi", "cuda"])
    monkeypatch.setattr(vp, "_probe_vainfo", lambda *a, **kw: {"usable": True, "av1": True})
    monkeypatch.setattr(vp, "_host_model", lambda: "")
    vp.reset_cache_for_tests()
    yield topology, calls
    vp.reset_cache_for_tests()


def test_probe_only_at_startup_and_discard_changed_evidence(desktop, monkeypatch, tmp_path):
    topology, calls = desktop
    assert vp.refresh_profile()["hardware_decode"]["status"] == "pending"
    assert not calls
    vp.warm_profile()
    assert calls[0]["render_node"] == "/dev/dri/renderD129"
    assert calls[0]["cache_dir"] == tmp_path
    profile = vp.refresh_profile()
    assert profile["av1_hwdec"] is True
    assert profile["av1_decode_paths"] == ["vaapi", "libdav1d"]
    assert len(calls) == 1
    profile["hardware_decode"]["codecs"]["av1"] = False
    assert vp.refresh_profile()["av1_hwdec"] is True

    for change in (
        lambda: topology["gpu_devices"][0].update(device_id="0x164f"),
        lambda: monkeypatch.setattr(gpu_decode, "_driver_identity", lambda backend: ["version2"]),
        lambda: monkeypatch.setenv("RELAYTV_IMAGE_REVISION", "new-build"),
        lambda: monkeypatch.setattr(gpu_decode, "_device_access", lambda *_: []),
    ):
        change()
        assert vp.refresh_profile()["hardware_decode"]["status"] == "pending"
        assert vp.verified_mpv_options() == []
        vp.warm_profile()
    assert len(calls) == len({c["fingerprint"] for c in calls}) == 5


def test_nvidia_requires_devices_and_real_av1_decode(desktop):
    topology, calls = desktop
    topology.update(gpu_vendor="nvidia", has_nvidia_runtime=False)
    vp.warm_profile()
    assert vp.get_profile()["hardware_decode"]["status"] == "unavailable"
    assert not calls
    topology.update(has_nvidia_runtime=True)
    vp.warm_profile()
    assert calls[0]["backend"] == "nvdec"
    assert vp.get_profile()["av1_hwdec"] is False
    assert vp.get_profile()["av1_decode_paths"] == ["libdav1d"]
    assert vp.verified_mpv_options() == [
        "--hwdec=nvdec,nvdec-copy",
        "--hwdec-codecs=h264,hevc,vc1,vp8,prores",
    ]


@pytest.mark.parametrize(
    "key,value",
    [
        ("MPV_ARGS", "--no-hwdec"),
        ("RELAYTV_MPV_HWDEC", "no"),
        ("RELAYTV_QT_SHELL_MPV_ARGS", "--hwdec-codecs=h264"),
        ("RELAYTV_QT_EXTERNAL_MPV_ARGS", "--hwdec=nvdec"),
        ("MPV_EXTRA_ARGS", "--vaapi-device=/dev/dri/renderD129"),
    ],
)
def test_operator_choices_skip_probe_and_override_warm_result(desktop, monkeypatch, key, value):
    _, calls = desktop
    vp.warm_profile()
    assert vp.verified_mpv_options()
    monkeypatch.setenv(key, value)
    assert not vp.verified_mpv_options()
    vp.warm_profile()
    assert len(calls) == 1
    assert vp.get_profile()["hardware_decode"]["status"] == "disabled"


def test_standard_external_and_embedded_players_share_selection(desktop, monkeypatch, tmp_path):
    vp.warm_profile()
    monkeypatch.setenv("MPV_ARGS", "--cache=yes")
    monkeypatch.setenv("MPV_LOG_FILE", str(tmp_path / "mpv.log"))
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(player, "_effective_audio_device", lambda *a, **kw: "")
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: None)
    monkeypatch.setattr(player, "_record_startup_audio_volume_state", lambda *a: None)
    monkeypatch.setattr(player, "QT_SHELL_PROC", None)
    env = {}
    monkeypatch.setattr(player.subprocess, "Popen", lambda args, **kw: env.update(kw["env"]))
    url = "https://example.com/movie.mkv"
    standard = player._build_mpv_args(url, None, "x11")
    external = player._build_qt_external_mpv_args(url, None)
    player._start_qt_shell(url)
    assert "RELAYTV_QT_SHELL_MPV_ARGS" not in os.environ
    for args in (standard, external, shlex.split(env["RELAYTV_QT_SHELL_MPV_ARGS"])):
        assert [a for a in args if a.startswith("--hwdec=")] == ["--hwdec=vaapi,vaapi-copy"]
        assert "--hwdec-codecs=h264,hevc,av1,vc1,vp8,prores" in args
        assert "--vaapi-device=/dev/dri/renderD129" in args
        assert "--cache=yes" in args


def test_missing_vainfo_and_probe_error_keep_usable_profile(desktop, monkeypatch):
    monkeypatch.setattr(vp, "_probe_vainfo", lambda *a, **kw: {"usable": False})
    vp.warm_profile()
    assert vp.get_profile()["decode_profile"] == "vaapi_generic"

    def fail(**kwargs):
        raise OSError("unavailable device")

    monkeypatch.setattr(gpu_probe, "verify", fail)
    vp.warm_profile()
    profile = vp.get_profile()
    assert profile["hardware_decode"]["status"] == "unavailable"
    assert profile["av1_hwdec"] is False
    assert vp.verified_mpv_options() == []


def test_tuning_and_display_invalidation_preserve_selection(desktop, monkeypatch):
    monkeypatch.setenv("MPV_ARGS", "--hwdec-extra-frames=8")
    vp.warm_profile()
    flags = vp.verified_mpv_options()
    assert "--hwdec=vaapi,vaapi-copy" in flags
    vp.invalidate_cache()
    assert vp.verified_mpv_options() == flags


def test_unmeasured_av1_is_not_a_negative_result(desktop, monkeypatch):
    monkeypatch.setenv("RELAYTV_MPV_HWDEC", "vaapi")
    vp.warm_profile()
    assert vp.get_profile()["av1_hwdec"] is None
    monkeypatch.delenv("RELAYTV_MPV_HWDEC")
    monkeypatch.setattr(
        gpu_probe,
        "verify",
        lambda **kw: {
            "backend": "vaapi",
            "status": "partial",
            "codecs": {"h264": True},
            "cached": False,
        },
    )
    vp.warm_profile()
    profile = dict(vp.get_profile(), display_cap_height=2160)
    assert profile["av1_hwdec"] is None
    assert vp.codec_requires_transcode(video_codec="av1", video_height=2160, profile=profile) == (
        False,
        "direct_ok",
    )


def test_gpu_choice_honors_mapped_render_nodes(tmp_path):
    drm, dev = tmp_path / "drm", tmp_path / "dev"
    for node, vendor in (("renderD128", "0x8086"), ("renderD129", "0x1002")):
        directory = drm / node / "device"
        directory.mkdir(parents=True)
        (directory / "vendor").write_text(vendor)
    (dev / "dri").mkdir(parents=True)
    (dev / "dri/renderD129").touch()
    topology = vp.host_topology.probe_gpu_topology(drm_root=drm, dev_root=dev, v4l2_root=tmp_path)
    assert topology["gpu_vendor"] == "amd"
    assert (
        vp._select_vainfo_render_node(topology["gpu_devices"], topology["render_nodes"], "intel")
        == ""
    )


def test_container_identity_cache_tracks_library_search_path(monkeypatch, tmp_path):
    from unittest.mock import Mock

    probe = Mock(return_value="/nonexistent/mpv")
    monkeypatch.setattr(gpu_decode.shutil, "which", probe)
    monkeypatch.setattr(gpu_probe, "PROBE_CLIPS_DIR", tmp_path)
    gpu_decode._driver_identity("vaapi")
    gpu_decode._driver_identity("vaapi")
    probe.assert_called_once()
    monkeypatch.setenv("LIBVA_DRIVERS_PATH", str(tmp_path))
    gpu_decode._driver_identity("vaapi")
    assert probe.call_count == 2
