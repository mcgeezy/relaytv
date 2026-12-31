# SPDX-License-Identifier: GPL-3.0-only
"""Revert-proof tests for host topology, runtime decode probing, single-flight caching, and LAN fallback."""

from __future__ import annotations

import errno
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from relaytv_app import (
    container_entrypoint,
    device_identity,
    devices,
    host_topology,
    state,
    video_profile,
)
from relaytv_app.main import create_app


# ---------------------------------------------------------------------------
# Helpers for synthetic sysfs/devfs trees
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_drm_node(
    drm_root: Path,
    dev_root: Path,
    name: str,
    *,
    vendor_id: str = "",
    device_id: str = "",
    driver: str = "",
    create_dev_node: bool = True,
) -> None:
    dev_dir = drm_root / name / "device"
    dev_dir.mkdir(parents=True, exist_ok=True)
    if vendor_id:
        _write(dev_dir / "vendor", f"{vendor_id}\n")
    if device_id:
        _write(dev_dir / "device", f"{device_id}\n")
    if driver:
        _write(dev_dir / "uevent", f"DRIVER={driver}\n")
    if create_dev_node and name.startswith("renderD"):
        _write(dev_root / "dri" / name, "")


def _make_v4l2_node(
    v4l2_root: Path,
    dev_root: Path,
    video_name: str,
    driver_name: str,
    *,
    create_dev_node: bool = True,
) -> None:
    _write(v4l2_root / video_name / "name", f"{driver_name}\n")
    if create_dev_node:
        _write(dev_root / video_name, "")


# ---------------------------------------------------------------------------
# 1. host_topology tests
# ---------------------------------------------------------------------------


def test_host_model_device_tree_and_cpuinfo_fallback_ignores_x86_numeric_model(
    tmp_path: Path,
) -> None:
    dt_model = tmp_path / "dt_model"
    cpuinfo = tmp_path / "cpuinfo"

    # Device-tree model wins and strips NUL terminators
    _write(dt_model, "Raspberry Pi 5 Model B Rev 1.0\x00\n")
    _write(cpuinfo, "Model\t\t: Fallback Model\n")
    assert (
        host_topology.host_model(model_paths=(dt_model,), cpuinfo_path=cpuinfo)
        == "Raspberry Pi 5 Model B Rev 1.0"
    )

    # ARM /proc/cpuinfo Model: fallback when device-tree is absent
    missing_dt = tmp_path / "missing_dt"
    _write(cpuinfo, "processor\t: 0\nModel\t\t: Raspberry Pi 4 Model B Rev 1.4\n")
    assert (
        host_topology.host_model(model_paths=(missing_dt,), cpuinfo_path=cpuinfo)
        == "Raspberry Pi 4 Model B Rev 1.4"
    )

    # x86 /proc/cpuinfo numeric "model : 142" must NOT match as a host board model
    _write(
        cpuinfo,
        "processor\t: 0\n"
        "vendor_id\t: GenuineIntel\n"
        "cpu family\t: 6\n"
        "model\t\t: 142\n"
        "model name\t: Intel(R) Core(TM) i5-8250U CPU @ 1.60GHz\n",
    )
    assert host_topology.host_model(model_paths=(missing_dt,), cpuinfo_path=cpuinfo) == ""


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("Raspberry Pi 5 Model B Rev 1.0", 5),
        ("Raspberry Pi 500 Rev 1.0", 5),
        ("Pi 500", 5),
        ("Raspberry Pi Compute Module 5 Rev 1.0", 5),
        ("Raspberry Pi 4 Model B Rev 1.4", 4),
        ("Raspberry Pi 400 Rev 1.0", 4),
        ("Pi 400", 4),
        ("Raspberry Pi Compute Module 4 Rev 1.0", 4),
        ("Raspberry Pi 3 Model B Plus Rev 1.3", 3),
        ("Raspberry Pi Compute Module 3 Plus Rev 1.0", 3),
        ("Raspberry Pi Zero 2 W Rev 1.0", 3),
        ("Raspberry Pi Model B", 4),
        ("Generic Rockchip RK3588", None),
        ("", None),
    ],
)
def test_pi_generation_models(model: str, expected: int | None) -> None:
    assert host_topology.pi_generation(model) is expected


def test_container_entrypoint_recognizes_pi500_and_cm5(monkeypatch: pytest.MonkeyPatch) -> None:
    for model in ("Raspberry Pi 500 Rev 1.0", "Raspberry Pi Compute Module 5 Rev 1.0"):
        monkeypatch.setattr(container_entrypoint, "_host_model", lambda m=model: m)
        assert container_entrypoint._host_profile({}) == "raspi"


def test_probe_gpu_topology_vendors_virtual_nvidia_and_v4l2(tmp_path: Path) -> None:
    # Intel (0x8086)
    intel_drm = tmp_path / "intel" / "drm"
    intel_dev = tmp_path / "intel" / "dev"
    _make_drm_node(
        intel_drm, intel_dev, "renderD128", vendor_id="0x8086", device_id="0x3e9b", driver="i915"
    )
    _write(intel_drm / "card0-HDMI-A-1" / "status", "connected\n")
    intel_topo = host_topology.probe_gpu_topology(
        drm_root=intel_drm,
        v4l2_root=tmp_path / "intel" / "v4l2",
        dev_root=intel_dev,
        proc_nvidia=tmp_path / "intel" / "nvidia_ver",
    )
    assert intel_topo["gpu_vendor"] == "intel"
    assert intel_topo["is_virtual_only"] is False
    assert intel_topo["has_nvidia_runtime"] is False
    assert intel_topo["render_nodes"] == [str(intel_dev / "dri" / "renderD128")]
    # Connector dirs like card0-HDMI-A-1 must not be listed in gpu_devices
    assert [d["node"] for d in intel_topo["gpu_devices"]] == ["renderD128"]

    # AMD (0x1002)
    amd_drm = tmp_path / "amd" / "drm"
    amd_dev = tmp_path / "amd" / "dev"
    _make_drm_node(
        amd_drm, amd_dev, "renderD128", vendor_id="0x1002", device_id="0x164e", driver="amdgpu"
    )
    amd_topo = host_topology.probe_gpu_topology(
        drm_root=amd_drm,
        v4l2_root=tmp_path / "amd" / "v4l2",
        dev_root=amd_dev,
        proc_nvidia=tmp_path / "amd" / "nvidia_ver",
    )
    assert amd_topo["gpu_vendor"] == "amd"
    assert amd_topo["is_virtual_only"] is False

    # NVIDIA (0x10de) without vs with /dev/nvidiactl
    nv_drm = tmp_path / "nv" / "drm"
    nv_dev = tmp_path / "nv" / "dev"
    _make_drm_node(
        nv_drm, nv_dev, "card0", vendor_id="0x10de", device_id="0x2204", driver="nvidia"
    )
    nv_without = host_topology.probe_gpu_topology(
        drm_root=nv_drm,
        v4l2_root=tmp_path / "nv" / "v4l2",
        dev_root=nv_dev,
        proc_nvidia=tmp_path / "nv" / "nvidia_ver",
    )
    assert nv_without["gpu_vendor"] == "nvidia"
    assert nv_without["has_nvidia_runtime"] is False

    _write(nv_dev / "nvidiactl", "")
    _write(nv_dev / "nvidia1", "")
    nv_with = host_topology.probe_gpu_topology(
        drm_root=nv_drm,
        v4l2_root=tmp_path / "nv" / "v4l2",
        dev_root=nv_dev,
        proc_nvidia=tmp_path / "nv" / "nvidia_ver",
    )
    assert nv_with["gpu_vendor"] == "nvidia"
    assert nv_with["has_nvidia_runtime"] is True

    # virtio_gpu (0x1af4) VM
    vm_drm = tmp_path / "vm" / "drm"
    vm_dev = tmp_path / "vm" / "dev"
    _make_drm_node(
        vm_drm, vm_dev, "renderD128", vendor_id="0x1af4", device_id="0x1050", driver="virtio_gpu"
    )
    vm_topo = host_topology.probe_gpu_topology(
        drm_root=vm_drm,
        v4l2_root=tmp_path / "vm" / "v4l2",
        dev_root=vm_dev,
        proc_nvidia=tmp_path / "vm" / "nvidia_ver",
    )
    assert vm_topo["gpu_vendor"] == "virtual"
    assert vm_topo["is_virtual_only"] is True

    # Pi 4 V4L2: stateless rpi-hevc-dec alone vs stateful bcm2835-codec-decode
    pi_drm = tmp_path / "pi" / "drm"
    pi_v4l2 = tmp_path / "pi" / "v4l2"
    pi_dev = tmp_path / "pi" / "dev"
    _make_drm_node(pi_drm, pi_dev, "card1", driver="vc4-drm")
    _make_v4l2_node(pi_v4l2, pi_dev, "video19", "rpi-hevc-dec")
    _make_v4l2_node(pi_v4l2, pi_dev, "video11", "bcm2835-codec-encode")
    pi_stateless = host_topology.probe_gpu_topology(
        drm_root=pi_drm,
        v4l2_root=pi_v4l2,
        dev_root=pi_dev,
        proc_nvidia=tmp_path / "pi" / "nvidia_ver",
    )
    assert pi_stateless["gpu_vendor"] == "arm"
    assert pi_stateless["v4l2_decoders"] == ["rpi-hevc-dec"]
    assert pi_stateless["has_v4l2m2m_decode"] is False

    _make_v4l2_node(pi_v4l2, pi_dev, "video10", "bcm2835-codec-decode")
    pi_stateful = host_topology.probe_gpu_topology(
        drm_root=pi_drm,
        v4l2_root=pi_v4l2,
        dev_root=pi_dev,
        proc_nvidia=tmp_path / "pi" / "nvidia_ver",
    )
    assert pi_stateful["v4l2_decoders"] == ["bcm2835-codec-decode", "rpi-hevc-dec"]
    assert pi_stateful["has_v4l2m2m_decode"] is True


# ---------------------------------------------------------------------------
# 2. video_profile runtime hardware probing tests
# ---------------------------------------------------------------------------


def _patch_profile_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    arch: str,
    model: str,
    topology: dict,
    hwaccels_stdout: str,
    decoders_stdout: str,
    vainfo_result: subprocess.CompletedProcess | None = None,
    mpv_hwdec_stdout: str = "",
    connectors: list[dict] | None = None,
    active_mode: tuple[str, int | None] = ("", None),
    drm_connector_setting: str = "",
    dri_lib_root: Path | None = None,
    vulkan_icd_dirs: tuple[Path, ...] = (),
) -> None:
    video_profile.reset_cache_for_tests()
    for var in (
        "RELAYTV_DISPLAY_CAP_HEIGHT",
        "RELAYTV_VIDEO_PROFILE_ALLOW_AV1",
        "RELAYTV_PI_GENERATION",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(video_profile.platform, "machine", lambda: arch)
    monkeypatch.setattr(host_topology, "host_model", lambda **kw: model)
    monkeypatch.setattr(host_topology, "probe_gpu_topology", lambda **kw: dict(topology))
    monkeypatch.setattr(devices, "list_drm_connectors", lambda: list(connectors or []))
    monkeypatch.setattr(video_profile, "_display_active_mode_from_sysfs", lambda: active_mode)
    monkeypatch.setattr(state, "get_settings", lambda: {"drm_connector": drm_connector_setting})
    if dri_lib_root is not None:
        monkeypatch.setattr(video_profile, "_DRI_LIB_ROOT", dri_lib_root)
    monkeypatch.setattr(video_profile, "_VULKAN_ICD_DIRS", vulkan_icd_dirs)

    def _fake_run(argv: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess:
        if argv[:2] == ["ffmpeg", "-hide_banner"] and "-hwaccels" in argv:
            return subprocess.CompletedProcess(argv, 0, hwaccels_stdout, "")
        if argv[:2] == ["ffmpeg", "-hide_banner"] and "-decoders" in argv:
            return subprocess.CompletedProcess(argv, 0, decoders_stdout, "")
        if argv and argv[0] == "vainfo":
            if vainfo_result is not None:
                return vainfo_result
            return subprocess.CompletedProcess(argv, 127, "", "not found")
        if argv and argv[0] == "mpv":
            return subprocess.CompletedProcess(argv, 0, mpv_hwdec_stdout, "")
        return subprocess.CompletedProcess(argv, 1, "", "unexpected command")

    monkeypatch.setattr(video_profile, "_run", _fake_run)


def test_video_profile_intel_gen95_qsv_without_av1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vainfo_out = (
        "libva info: VA-API version 1.20.0\n"
        "vainfo: Driver version: Intel iHD driver for Intel(R) Gen Graphics - 24.1.0\n"
        "      VAProfileH264High               : VAEntrypointVLD\n"
        "      VAProfileHEVCMain10             : VAEntrypointVLD\n"
        "      VAProfileVP9Profile0            : VAEntrypointVLD\n"
    )
    _patch_profile_env(
        monkeypatch,
        arch="x86_64",
        model="",
        topology={
            "gpu_vendor": "intel",
            "gpu_devices": [
                {
                    "node": "renderD128",
                    "vendor_id": "0x8086",
                    "device_id": "0x3e9b",
                    "driver": "i915",
                    "vendor": "intel",
                }
            ],
            "is_virtual_only": False,
            "has_nvidia_runtime": False,
            "v4l2_decoders": [],
            "has_v4l2m2m_decode": False,
            "render_nodes": ["/dev/dri/renderD128"],
        },
        hwaccels_stdout="Hardware acceleration methods:\nvaapi\nqsv\ncuda\ndrm\nvulkan\nopencl\n",
        decoders_stdout=" V....D libdav1d             dav1d AV1 decoder (codec av1)\n",
        vainfo_result=subprocess.CompletedProcess(["vainfo"], 0, vainfo_out, ""),
        dri_lib_root=tmp_path / "empty_lib",
    )

    profile = video_profile.get_profile(force_refresh=True)
    assert profile["decode_profile"] == "intel_amd64_qsv"
    assert profile["gpu_vendor"] == "intel"
    assert profile["vaapi_driver"] == "iHD"
    assert profile["vaapi_hevc_10bit"] is True
    assert profile["av1_decode_paths"] == ["libdav1d"]
    assert profile["av1_hwdec"] is False
    assert profile["av1_allowed"] is True
    assert "qsv" in profile["hwaccels"]
    assert "vaapi" in profile["hwaccels"]
    assert "cuda" not in profile["hwaccels"]
    assert "opencl" not in profile["hwaccels"]


def test_video_profile_intel_without_va_driver_falls_back_to_software(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    empty_lib = tmp_path / "no_va_drivers"
    empty_lib.mkdir()
    _patch_profile_env(
        monkeypatch,
        arch="x86_64",
        model="",
        topology={
            "gpu_vendor": "intel",
            "gpu_devices": [
                {
                    "node": "renderD128",
                    "vendor_id": "0x8086",
                    "device_id": "0x3e9b",
                    "driver": "i915",
                    "vendor": "intel",
                }
            ],
            "is_virtual_only": False,
            "has_nvidia_runtime": False,
            "v4l2_decoders": [],
            "has_v4l2m2m_decode": False,
            "render_nodes": ["/dev/dri/renderD128"],
        },
        hwaccels_stdout="Hardware acceleration methods:\nvaapi\nqsv\ncuda\ndrm\nvulkan\n",
        decoders_stdout=" V....D libdav1d             dav1d AV1 decoder (codec av1)\n",
        vainfo_result=subprocess.CompletedProcess(["vainfo"], 127, "", "not found"),
        dri_lib_root=empty_lib,
    )

    profile = video_profile.get_profile(force_refresh=True)
    assert profile["decode_profile"] == "software"
    assert "qsv" not in profile["hwaccels"]
    assert "vaapi" not in profile["hwaccels"]
    assert profile["vaapi_driver"] == ""
    assert profile["vaapi_hevc_10bit"] is False


def test_video_profile_amd_radeon_with_av1_and_hevc10(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vainfo_out = (
        "vainfo: Driver version: Mesa Gallium driver 24.0.9 for AMD Radeon Graphics (radeonsi)\n"
        "      VAProfileHEVCMain10             : VAEntrypointVLD\n"
        "      VAProfileAV1Profile0            : VAEntrypointVLD\n"
    )
    _patch_profile_env(
        monkeypatch,
        arch="x86_64",
        model="",
        topology={
            "gpu_vendor": "amd",
            "gpu_devices": [
                {
                    "node": "renderD128",
                    "vendor_id": "0x1002",
                    "device_id": "0x164e",
                    "driver": "amdgpu",
                    "vendor": "amd",
                }
            ],
            "is_virtual_only": False,
            "has_nvidia_runtime": False,
            "v4l2_decoders": [],
            "has_v4l2m2m_decode": False,
            "render_nodes": ["/dev/dri/renderD128"],
        },
        hwaccels_stdout="Hardware acceleration methods:\nvaapi\nqsv\ncuda\ndrm\n",
        decoders_stdout=" V....D libdav1d             dav1d AV1 decoder (codec av1)\n",
        vainfo_result=subprocess.CompletedProcess(["vainfo"], 0, vainfo_out, ""),
        dri_lib_root=tmp_path / "empty_lib",
    )

    profile = video_profile.get_profile(force_refresh=True)
    assert profile["decode_profile"] == "vaapi_generic"
    assert profile["gpu_vendor"] == "amd"
    assert profile["vaapi_driver"] == "radeonsi"
    assert profile["vaapi_hevc_10bit"] is True
    # An advertised VAProfileAV1Profile0 alone cannot establish hardware decode.
    assert profile["av1_decode_paths"] == ["libdav1d"]
    assert profile["av1_hwdec"] is False
    assert "qsv" not in profile["hwaccels"]
    assert "vaapi" in profile["hwaccels"]


def test_video_profile_virtio_vm_clears_hwaccels_and_uses_software(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_profile_env(
        monkeypatch,
        arch="x86_64",
        model="",
        topology={
            "gpu_vendor": "virtual",
            "gpu_devices": [
                {
                    "node": "renderD128",
                    "vendor_id": "0x1af4",
                    "device_id": "0x1050",
                    "driver": "virtio_gpu",
                    "vendor": "virtual",
                }
            ],
            "is_virtual_only": True,
            "has_nvidia_runtime": False,
            "v4l2_decoders": [],
            "has_v4l2m2m_decode": False,
            "render_nodes": ["/dev/dri/renderD128"],
        },
        hwaccels_stdout="Hardware acceleration methods:\nvaapi\nqsv\ncuda\ndrm\nvulkan\n",
        decoders_stdout=" V....D libdav1d             dav1d AV1 decoder (codec av1)\n",
        dri_lib_root=tmp_path / "empty_lib",
    )

    profile = video_profile.get_profile(force_refresh=True)
    assert profile["hwaccels"] == []
    assert profile["decode_profile"] == "software"
    assert profile["av1_hwdec"] is False


def test_video_profile_pi4_reports_v4l2m2m_without_fake_nvdec_and_blocks_av1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_profile_env(
        monkeypatch,
        arch="aarch64",
        model="Raspberry Pi 4 Model B Rev 1.4",
        topology={
            "gpu_vendor": "arm",
            "gpu_devices": [
                {
                    "node": "card1",
                    "vendor_id": "",
                    "device_id": "",
                    "driver": "vc4-drm",
                    "vendor": "arm",
                }
            ],
            "is_virtual_only": False,
            "has_nvidia_runtime": False,
            "v4l2_decoders": ["bcm2835-codec-decode", "rpi-hevc-dec"],
            "has_v4l2m2m_decode": True,
            "render_nodes": [],
        },
        hwaccels_stdout="Hardware acceleration methods:\ndrm\ncuda\nvaapi\n",
        decoders_stdout=(
            " V....D libdav1d             dav1d AV1 decoder (codec av1)\n"
            " V....D h264_v4l2m2m         V4L2 mem2mem H.264 decoder (codec h264)\n"
            " V....D av1_cuvid            Nvidia CUVID AV1 decoder (codec av1)\n"
        ),
        mpv_hwdec_stdout="nvdec (av1-nvdec)\nvaapi (av1-vaapi)\n",
        dri_lib_root=tmp_path / "empty_lib",
    )

    profile = video_profile.get_profile(force_refresh=True)
    assert profile["decode_profile"] == "arm_safe"
    assert profile["pi_generation"] == 4
    assert "v4l2m2m" in profile["hwaccels"]
    assert "cuda" not in profile["hwaccels"]
    assert "nvdec" not in profile["av1_decode_paths"]
    assert profile["av1_decode_paths"] == ["libdav1d"]
    assert profile["av1_hwdec"] is False
    assert profile["av1_allowed"] is False
    assert profile["v4l2_decoders"] == ["bcm2835-codec-decode", "rpi-hevc-dec"]


# ---------------------------------------------------------------------------
# 3. Display cap, EDID preference, connector discovery & fb0 non-clobber
# ---------------------------------------------------------------------------


def test_list_drm_connectors_discovers_dsi_lvds_dvi_and_displayport(tmp_path: Path) -> None:
    drm_root = tmp_path / "drm"
    for name, status, modes in (
        ("card0-DSI-1", "connected", "800x480\n"),
        ("card0-LVDS-1", "connected", "1366x768\n"),
        ("card0-DVI-D-1", "disconnected", ""),
        ("card1-DisplayPort-1", "connected", "2560x1440\n"),
        ("card0-HDMI-A-1", "connected", "3840x2160\n"),
        ("card0-VGA-1", "connected", "1024x768\n"),
    ):
        _write(drm_root / name / "status", f"{status}\n")
        _write(drm_root / name / "modes", modes)

    found = devices.list_drm_connectors(base=str(drm_root))
    names = [c["connector"] for c in found]
    assert "DSI-1" in names
    assert "LVDS-1" in names
    assert "DVI-D-1" in names
    assert "DisplayPort-1" in names
    assert "HDMI-A-1" in names
    assert "VGA-1" not in names


def test_display_cap_prefers_3840x2160_over_dci_4096x2160_and_honors_configured_connector() -> None:
    # 3840x2160 preferred regardless of whether 4096x2160 appears before or after it
    for modes in (
        ["3840x2160", "4096x2160", "1920x1080"],
        ["4096x2160", "3840x2160", "1920x1080"],
    ):
        conn, mode, height = video_profile._display_cap_from_drm(
            [{"sys_name": "card1-HDMI-A-1", "connector": "HDMI-A-1", "status": "connected", "modes": modes}]
        )
        assert conn == "HDMI-A-1"
        assert mode == "3840x2160"
        assert height == 2160

    # Configured drm_connector="HDMI-A-2" selects HDMI-A-2's 1080p cap over HDMI-A-1's 2160p
    dual = [
        {
            "sys_name": "card1-HDMI-A-1",
            "connector": "HDMI-A-1",
            "status": "connected",
            "modes": ["3840x2160", "1920x1080"],
        },
        {
            "sys_name": "card1-HDMI-A-2",
            "connector": "HDMI-A-2",
            "status": "connected",
            "modes": ["1920x1080", "1280x720"],
        },
    ]
    conn, mode, height = video_profile._display_cap_from_drm(dual, preferred_connector="HDMI-A-2")
    assert conn == "HDMI-A-2"
    assert mode == "1920x1080"
    assert height == 1080


def test_fb0_does_not_clobber_connected_drm_2160p_and_serves_as_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base_topo = {
        "gpu_vendor": "intel",
        "gpu_devices": [],
        "is_virtual_only": False,
        "has_nvidia_runtime": False,
        "v4l2_decoders": [],
        "has_v4l2m2m_decode": False,
        "render_nodes": [],
    }
    # Connected 2160p DRM + 1080p fb0 -> DRM 2160p MUST win while display_active_mode stays 1920x1080
    _patch_profile_env(
        monkeypatch,
        arch="x86_64",
        model="",
        topology=base_topo,
        hwaccels_stdout="",
        decoders_stdout="",
        connectors=[
            {
                "sys_name": "card1-HDMI-A-1",
                "connector": "HDMI-A-1",
                "status": "connected",
                "modes": ["3840x2160", "4096x2160", "1920x1080"],
            },
            {
                "sys_name": "card1-HDMI-A-2",
                "connector": "HDMI-A-2",
                "status": "connected",
                "modes": ["1920x1080"],
            },
        ],
        active_mode=("1920x1080", 1080),
        dri_lib_root=tmp_path,
    )
    prof_drm = video_profile.get_profile(force_refresh=True)
    assert prof_drm["display_cap_height"] == 2160
    assert prof_drm["display_cap_source"] == "drm"
    assert prof_drm["display_preferred_mode"] == "3840x2160"
    assert prof_drm["display_active_mode"] == "1920x1080"

    # Configured drm_connector="HDMI-A-2" in settings busts cache and picks 1080p
    monkeypatch.setattr(state, "get_settings", lambda: {"drm_connector": "HDMI-A-2"})
    prof_hdmi2 = video_profile.get_profile()
    assert prof_hdmi2["display_connected_connector"] == "HDMI-A-2"
    assert prof_hdmi2["display_cap_height"] == 1080
    assert prof_hdmi2["display_cap_source"] == "drm"

    # No connected DRM connectors -> falls back to fb0 active_mode
    monkeypatch.setattr(
        devices,
        "list_drm_connectors",
        lambda: [{"sys_name": "card1-HDMI-A-1", "connector": "HDMI-A-1", "status": "disconnected", "modes": []}],
    )
    prof_fb = video_profile.get_profile()
    assert prof_fb["display_cap_height"] == 1080
    assert prof_fb["display_cap_source"] == "active_mode"
    assert prof_fb["display_active_mode"] == "1920x1080"

    # Verify fb0/mode is checked before fb0/modes in the real sysfs reader
    assert video_profile._FB_SYSFS_CANDIDATES.index(
        "/sys/class/graphics/fb0/mode"
    ) < video_profile._FB_SYSFS_CANDIDATES.index("/sys/class/graphics/fb0/modes")
    assert video_profile._FB_SYSFS_CANDIDATES.index(
        "/sys/class/graphics/fb1/mode"
    ) < video_profile._FB_SYSFS_CANDIDATES.index("/sys/class/graphics/fb1/modes")
    monkeypatch.undo()
    fb_mode = tmp_path / "fb0_mode"
    fb_modes = tmp_path / "fb0_modes"
    _write(fb_mode, "U:1920x1080p-60\n")
    _write(fb_modes, "U:1280x720p-60\n")
    assert video_profile._display_active_mode_from_sysfs((str(fb_mode), str(fb_modes))) == (
        "1920x1080",
        1080,
    )


# ---------------------------------------------------------------------------
# 4. Single-flight concurrency stampede & hotplug invalidation tests
# ---------------------------------------------------------------------------


def test_video_profile_single_flight_stampede_and_hotplug_invalidation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    video_profile.reset_cache_for_tests()
    monkeypatch.setenv("RELAYTV_VIDEO_PROFILE_TTL_SEC", "300")

    drm_root = tmp_path / "drm"
    snd_root = tmp_path / "snd"
    dri_root = tmp_path / "dri"
    snd_root.mkdir()
    dri_root.mkdir()
    status_file = drm_root / "card0-HDMI-A-1" / "status"
    _write(status_file, "disconnected\n")

    real_fp = host_topology.hardware_hotplug_fingerprint
    monkeypatch.setattr(
        host_topology,
        "hardware_hotplug_fingerprint",
        lambda: real_fp(drm_root=drm_root, snd_root=snd_root, dri_root=dri_root),
    )

    entered = threading.Event()
    release = threading.Event()
    build_count = 0
    count_lock = threading.Lock()

    def _slow_build(**kwargs) -> dict:
        nonlocal build_count
        with count_lock:
            build_count += 1
            n = build_count
        if n == 1:
            entered.set()
            assert release.wait(timeout=5.0)
        return {"decode_profile": "software", "build_seq": n}

    monkeypatch.setattr(video_profile, "_build_profile", _slow_build)

    results: list[dict] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            results.append(video_profile.get_profile())
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    threads[0].start()
    assert entered.wait(timeout=3.0), "first caller did not enter _build_profile"
    for t in threads[1:]:
        t.start()
    # Give sibling threads a moment to reach the condition wait
    threading.Event().wait(0.05)
    release.set()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert len(results) == 8
    assert build_count == 1
    assert all(r["build_seq"] == 1 for r in results)

    # Subsequent call within TTL performs 0 rebuilds
    cached = video_profile.get_profile()
    assert cached["build_seq"] == 1
    assert build_count == 1

    # Sysfs hotplug mutation (disconnected -> connected) busts cache immediately
    _write(status_file, "connected\n")
    after_hotplug = video_profile.get_profile()
    assert after_hotplug["build_seq"] == 2
    assert build_count == 2

    # Explicit force_refresh rebuilds again
    forced = video_profile.get_profile(force_refresh=True)
    assert forced["build_seq"] == 3
    assert build_count == 3


def test_devices_discover_single_flight_hotplug_and_http_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    devices.reset_cache_for_tests()
    video_profile.reset_cache_for_tests()

    drm_root = tmp_path / "drm"
    snd_root = tmp_path / "snd"
    dri_root = tmp_path / "dri"
    snd_root.mkdir()
    dri_root.mkdir()
    status_file = drm_root / "card0-HDMI-A-1" / "status"
    _write(status_file, "disconnected\n")

    real_fp = host_topology.hardware_hotplug_fingerprint
    monkeypatch.setattr(
        host_topology,
        "hardware_hotplug_fingerprint",
        lambda: real_fp(drm_root=drm_root, snd_root=snd_root, dri_root=dri_root),
    )

    entered = threading.Event()
    release = threading.Event()
    mpv_calls = 0
    alsa_calls = 0
    count_lock = threading.Lock()

    def _slow_mpv_probe() -> list[tuple[str, str]]:
        nonlocal mpv_calls
        with count_lock:
            mpv_calls += 1
            n = mpv_calls
        if n == 1:
            entered.set()
            assert release.wait(timeout=5.0)
        return [("alsa/hdmi:CARD=PCH,DEV=0", "HDA Intel PCH, LG TV/HDMI Audio Output")]

    def _count_alsa() -> list[dict[str, str]]:
        nonlocal alsa_calls
        with count_lock:
            alsa_calls += 1
        return []

    monkeypatch.setattr(devices, "_probe_mpv_audio_devices", _slow_mpv_probe)
    monkeypatch.setattr(devices, "list_alsa_devices", _count_alsa)
    monkeypatch.setattr(
        devices,
        "list_drm_connectors",
        lambda: [{"connector": "HDMI-A-1", "status": status_file.read_text().strip()}],
    )
    monkeypatch.setattr(
        devices,
        "cec_client_probe",
        lambda: {"cec_client_available": False, "adapters_reported": [], "raw": ""},
    )
    monkeypatch.setattr(devices, "list_cec_devices", lambda: [])
    monkeypatch.setattr(video_profile, "get_profile", lambda **kw: {"decode_profile": "software"})

    results: list[dict] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            results.append(devices.discover())
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    threads[0].start()
    assert entered.wait(timeout=3.0), "first caller did not enter _probe_mpv_audio_devices"
    for t in threads[1:]:
        t.start()
    threading.Event().wait(0.05)
    release.set()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert len(results) == 8
    assert mpv_calls == 1
    assert alsa_calls == 1

    # Cached hit performs 0 additional probes
    devices.discover()
    assert mpv_calls == 1
    assert alsa_calls == 1

    # Direct detect_audio_device() also reuses _MPV_AUDIO_CACHE -> still 1 probe
    assert devices.detect_audio_device() == "alsa/hdmi:CARD=PCH,DEV=0"
    assert mpv_calls == 1

    # Hotplug mutation (disconnected -> connected) invalidates cache
    _write(status_file, "connected\n")
    after_hotplug = devices.discover()
    assert mpv_calls == 2
    assert after_hotplug["drm_connectors"][0]["status"] == "connected"

    # GET /devices serves cache; GET /devices?refresh=true forces a fresh probe
    client = TestClient(create_app(testing=True))
    resp_cached = client.get("/devices")
    assert resp_cached.status_code == 200
    assert mpv_calls == 2

    resp_refresh = client.get("/devices?refresh=true")
    assert resp_refresh.status_code == 200
    assert mpv_calls == 3


def test_cec_client_probe_short_circuits_without_devices_or_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    devices.reset_cache_for_tests()
    calls: list[list[str]] = []

    monkeypatch.setattr(devices, "list_cec_devices", lambda: [])
    monkeypatch.setattr(devices.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        devices.subprocess,
        "run",
        lambda cmd, **kw: calls.append(list(cmd)) or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    out = devices.cec_client_probe()
    assert out["cec_client_available"] is False
    assert calls == []


# ---------------------------------------------------------------------------
# 5. device_identity offline LAN fallback, TTL cache & IPv6 base URL
# ---------------------------------------------------------------------------


def test_device_identity_offline_lan_fallback_and_ttl_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device_identity.reset_cache_for_tests()
    monkeypatch.delenv("RELAYTV_MDNS_HOST", raising=False)

    now = [100.0]
    monkeypatch.setattr(device_identity.time, "monotonic", lambda: now[0])

    connect_attempts: list[tuple[str, int]] = []

    class _FakeSocket:
        def __init__(self, family: int, socktype: int) -> None:
            self._ip = "127.0.0.1"

        def connect(self, addr: tuple[str, int]) -> None:
            connect_attempts.append(addr)
            if addr[0] == "8.8.8.8":
                raise OSError(errno.ENETUNREACH, "Network is unreachable")
            if addr[0] == "192.168.0.1":
                self._ip = "192.168.50.20"
                return
            raise OSError(errno.ENETUNREACH, "Network is unreachable")

        def getsockname(self) -> tuple[str, int]:
            return (self._ip, 12345)

        def close(self) -> None:
            pass

    monkeypatch.setattr(device_identity.socket, "socket", _FakeSocket)

    assert device_identity.local_ipv4() == "192.168.50.20"
    assert connect_attempts == [("8.8.8.8", 80), ("192.168.0.1", 80)]

    # Cached within 15s TTL -> zero additional socket connects
    now[0] = 110.0
    assert device_identity.local_ipv4() == "192.168.50.20"
    assert len(connect_attempts) == 2

    # Expired after >15s -> re-probes
    now[0] = 116.0
    assert device_identity.local_ipv4() == "192.168.50.20"
    assert len(connect_attempts) == 4


def test_video_profile_vainfo_missing_falls_back_to_dri_driver_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        video_profile,
        "_run",
        lambda argv, timeout=2.0: subprocess.CompletedProcess(argv, 127, "", "not found"),
    )

    dri_dir = tmp_path / "x86_64-linux-gnu" / "dri"
    dri_dir.mkdir(parents=True)
    # Missing driver .so -> unusable
    res_empty = video_profile._probe_vainfo(
        "/dev/dri/renderD128", gpu_vendor="intel", dri_lib_root=tmp_path
    )
    assert res_empty["usable"] is False

    # iHD_drv_video.so -> usable Intel iHD with 10-bit HEVC
    _write(dri_dir / "iHD_drv_video.so", "")
    res_ihd = video_profile._probe_vainfo(
        "/dev/dri/renderD128", gpu_vendor="intel", dri_lib_root=tmp_path
    )
    assert res_ihd == {
        "usable": True,
        "driver": "iHD",
        "av1": False,
        "hevc_10bit": True,
        "vp9": False,
    }

    # radeonsi_drv_video.so -> usable AMD radeonsi
    _write(dri_dir / "radeonsi_drv_video.so", "")
    res_amd = video_profile._probe_vainfo(
        "/dev/dri/renderD128", gpu_vendor="amd", dri_lib_root=tmp_path
    )
    assert res_amd["usable"] is True
    assert res_amd["driver"] == "radeonsi"
    assert res_amd["hevc_10bit"] is True


def test_device_identity_ipv6_local_base_url_brackets(monkeypatch: pytest.MonkeyPatch) -> None:
    device_identity.reset_cache_for_tests()
    monkeypatch.setenv("RELAYTV_PORT", "8787")

    monkeypatch.setenv("RELAYTV_MDNS_HOST", "2001:db8::42")
    assert device_identity.local_base_url() == "http://[2001:db8::42]:8787"

    monkeypatch.setenv("RELAYTV_MDNS_HOST", "[2001:db8::42]")
    assert device_identity.local_base_url() == "http://[2001:db8::42]:8787"

    monkeypatch.setenv("RELAYTV_MDNS_HOST", "192.168.50.20")
    assert device_identity.local_base_url() == "http://192.168.50.20:8787"


def test_device_identity_fib_trie_fallback_when_udp_and_getaddrinfo_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    device_identity.reset_cache_for_tests()
    monkeypatch.delenv("RELAYTV_MDNS_HOST", raising=False)

    fib_trie = tmp_path / "fib_trie"
    _write(
        fib_trie,
        "Local:\n"
        "  |-- 127.0.0.1\n"
        "     /32 host LOCAL\n"
        "  |-- 10.42.0.15\n"
        "     /32 host LOCAL\n",
    )

    class _FailingSocket:
        def __init__(self, family: int, socktype: int) -> None:
            pass

        def connect(self, addr: tuple[str, int]) -> None:
            raise OSError(errno.ENETUNREACH, "Network is unreachable")

        def close(self) -> None:
            pass

    monkeypatch.setattr(device_identity.socket, "socket", _FailingSocket)
    monkeypatch.setattr(device_identity.socket, "getaddrinfo", lambda *a, **k: [])
    monkeypatch.setattr(device_identity, "_SYS_CLASS_NET_PATH", tmp_path / "no_sys_net")
    monkeypatch.setattr(device_identity, "_FIB_TRIE_PATH", fib_trie)

    assert device_identity.local_ipv4() == "10.42.0.15"


def test_hybrid_intel_nvidia_without_cdi_and_virtio_secondary_render_node(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    drm_root = tmp_path / "drm"
    dev_root = tmp_path / "dev"
    (dev_root / "dri").mkdir(parents=True)

    # Hybrid laptop/mini-PC: card0/renderD128 Intel i915 + card1 NVIDIA nouveau without /dev/nvidia*
    _write(drm_root / "card0" / "device" / "vendor", "0x8086")
    _write(drm_root / "card0" / "device" / "device", "0x5917")
    _write(drm_root / "card0" / "device" / "uevent", "DRIVER=i915\n")
    _write(drm_root / "renderD128" / "device" / "vendor", "0x8086")
    _write(drm_root / "renderD128" / "device" / "device", "0x5917")
    _write(drm_root / "renderD128" / "device" / "uevent", "DRIVER=i915\n")
    _write(dev_root / "dri" / "renderD128", "")

    _write(drm_root / "card1" / "device" / "vendor", "0x10de")
    _write(drm_root / "card1" / "device" / "device", "0x1d10")
    _write(drm_root / "card1" / "device" / "uevent", "DRIVER=nouveau\n")

    # A host driver and control node can leak through without a usable device.
    _write(tmp_path / "host_nvidia_proc", "NVRM version")
    _write(dev_root / "nvidiactl", "")
    topo = host_topology.probe_gpu_topology(
        drm_root=drm_root,
        v4l2_root=tmp_path / "v4l2",
        dev_root=dev_root,
        proc_nvidia=tmp_path / "host_nvidia_proc",
    )
    assert topo["has_nvidia_runtime"] is False
    assert topo["gpu_vendor"] == "intel"

    probed_nodes: list[str] = []

    def _fake_probe_vainfo(node: str, *, gpu_vendor: str = "", **_kw: object) -> dict[str, object]:
        probed_nodes.append(node)
        return {"usable": True, "driver": "iHD", "av1": False, "hevc_10bit": True, "vp9": True}

    video_profile.reset_cache_for_tests()
    monkeypatch.setattr(video_profile.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(video_profile.host_topology, "probe_gpu_topology", lambda: topo)
    monkeypatch.setattr(video_profile, "_probe_vainfo", _fake_probe_vainfo)
    monkeypatch.setattr(video_profile, "_ffmpeg_hwaccels", lambda: ["cuda", "vaapi", "qsv", "drm", "vulkan"])
    monkeypatch.setattr(video_profile, "_ffmpeg_decoders", lambda: {"libdav1d"})
    monkeypatch.setattr(video_profile.devices, "list_drm_connectors", lambda: [])
    monkeypatch.setattr(video_profile, "_display_active_mode_from_sysfs", lambda: ("", None))

    prof = video_profile.get_profile(force_refresh=True)
    assert prof["gpu_vendor"] == "intel"
    assert prof["decode_profile"] == "intel_amd64_qsv"
    assert probed_nodes == [str(dev_root / "dri" / "renderD128")]

    # VM with virtio_gpu on renderD128 + passed-through Intel iGPU on renderD129 selects renderD129!
    probed_nodes.clear()
    vm_topo = {
        "gpu_vendor": "intel",
        "gpu_devices": [
            {"node": "renderD128", "vendor": "virtual", "render_node": "/dev/dri/renderD128"},
            {"node": "renderD129", "vendor": "intel", "render_node": "/dev/dri/renderD129"},
        ],
        "is_virtual_only": False,
        "has_nvidia_runtime": False,
        "v4l2_decoders": [],
        "has_v4l2m2m_decode": False,
        "render_nodes": ["/dev/dri/renderD128", "/dev/dri/renderD129"],
    }
    monkeypatch.setattr(video_profile.host_topology, "probe_gpu_topology", lambda: vm_topo)
    prof_vm = video_profile.get_profile(force_refresh=True)
    assert prof_vm["decode_profile"] == "intel_amd64_qsv"
    assert probed_nodes == ["/dev/dri/renderD129"]

    # NVIDIA CDI container without /dev/dri still resolves nvidia_cuda when gpu_vendor == "nvidia".
    assert video_profile._decode_profile("x86_64", False, ["cuda"], gpu_vendor="nvidia") == "nvidia_cuda"
    assert video_profile._decode_profile("x86_64", False, ["qsv"]) == "software"


def test_single_flight_base_exception_does_not_wedge_caches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    video_profile.reset_cache_for_tests()
    devices.reset_cache_for_tests()

    calls = {"vp": 0, "dev": 0}

    def _boom_vp(**kwargs) -> dict[str, object]:
        calls["vp"] += 1
        if calls["vp"] == 1:
            raise SystemExit("simulated fatal exit in leader")
        return {"decode_profile": "software", "av1_allowed": False}

    monkeypatch.setattr(video_profile, "_build_profile", _boom_vp)
    with pytest.raises(SystemExit):
        video_profile.get_profile(force_refresh=True)
    assert video_profile._REFRESH_IN_PROGRESS is False
    recovered = video_profile.get_profile(force_refresh=True)
    assert recovered["decode_profile"] == "software"

    def _boom_mpv() -> list[tuple[str, str]]:
        calls["dev"] += 1
        if calls["dev"] == 1:
            raise SystemExit("simulated fatal exit in audio probe")
        return [("pulse/alsa_output.hdmi", "HDMI")]

    monkeypatch.setattr(devices, "_probe_mpv_audio_devices", _boom_mpv)
    monkeypatch.setattr(devices, "list_alsa_devices", lambda: [])
    monkeypatch.setattr(devices, "list_drm_connectors", lambda: [])
    monkeypatch.setattr(devices, "list_cec_devices", lambda: [])
    monkeypatch.setattr(
        devices,
        "cec_client_probe",
        lambda: {"cec_client_available": False, "adapters_reported": [], "raw": ""},
    )
    with pytest.raises(SystemExit):
        devices.discover(force_refresh=True)
    info = devices.discover(force_refresh=True)
    assert len(info["audio_devices"]) == 1


def test_drm_mode_updates_display_cap_and_fib_trie_deprioritizes_docker0(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    video_profile.reset_cache_for_tests()
    monkeypatch.delenv("RELAYTV_DISPLAY_CAP_HEIGHT", raising=False)
    monkeypatch.setattr(
        video_profile.devices,
        "list_drm_connectors",
        lambda: [{"connector": "HDMI-A-1", "status": "connected", "modes": ["3840x2160", "1920x1080"]}],
    )
    monkeypatch.setattr(state, "get_settings", lambda: {"drm_mode": "1920x1080@60"})
    monkeypatch.setattr(video_profile, "_ffmpeg_hwaccels", lambda: [])
    monkeypatch.setattr(video_profile, "_ffmpeg_decoders", lambda: set())
    prof = video_profile.get_profile(force_refresh=True)
    assert prof["display_cap_height"] == 1080
    assert prof["display_cap_source"] == "drm_mode"
    assert prof["display_connected_mode"] == "1920x1080"

    fib_trie = tmp_path / "fib_trie_docker"
    _write(
        fib_trie,
        "Local:\n"
        "  |-- 172.17.0.1\n"
        "     /32 host LOCAL\n"
        "  |-- 192.168.1.44\n"
        "     /32 host LOCAL\n",
    )
    assert device_identity._ipv4_from_fib_trie(fib_trie) == ["192.168.1.44", "172.17.0.1"]


def test_obj_identity_token_prevents_aba_gc_lambda_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc

    devices.reset_cache_for_tests()
    connected = [{"connector": "HDMI-A-1", "status": "connected"}]

    def _run_with_ephemeral_lambda(card: str) -> str:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                devices,
                "_probe_mpv_audio_devices",
                lambda: [(f"alsa/hdmi:CARD={card},DEV=0", f"HDMI {card}")],
            )
            return devices.detect_audio_device(drm_connectors=connected)

    assert _run_with_ephemeral_lambda("NVidia") == "alsa/hdmi:CARD=NVidia,DEV=0"
    gc.collect()
    assert _run_with_ephemeral_lambda("vc4hdmi") == "alsa/hdmi:CARD=vc4hdmi,DEV=0"
