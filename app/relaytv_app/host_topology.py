# SPDX-License-Identifier: GPL-3.0-only
"""Pure-stdlib hardware topology and hotplug fingerprinting helpers.

This is a leaf module with zero internal ``relaytv_app`` dependencies so
``container_entrypoint.py`` can import it safely at container boot.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any
import weakref


class ObjIdentityToken:
    """Weak-reference identity token immune to CPython id() address reuse after GC."""

    __slots__ = ("_ref", "_id", "_strong")

    def __init__(self, obj: Any) -> None:
        self._id = id(obj)
        try:
            self._ref = weakref.ref(obj)
            self._strong = None
        except TypeError:
            self._ref = None
            self._strong = obj

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ObjIdentityToken):
            return False
        if self._ref is not None and other._ref is not None:
            a = self._ref()
            b = other._ref()
            return a is not None and a is b
        if self._ref is None and other._ref is None:
            return self._strong is other._strong and self._id == other._id
        return False

_PCI_VENDOR_MAP: dict[str, str] = {
    "0x8086": "intel",
    "0x1002": "amd",
    "0x10de": "nvidia",
    "0x1af4": "virtual",
    "0x1234": "virtual",
    "0x1b36": "virtual",
    "0x15ad": "virtual",
}

_VIRTUAL_DRM_DRIVERS: frozenset[str] = frozenset(
    {
        "virtio_gpu",
        "virtio-pci",
        "vkms",
        "simpledrm",
        "bochs-drm",
        "qxl",
        "vmwgfx",
        "evdi",
        "udl",
    }
)

_ARM_DRM_DRIVERS: frozenset[str] = frozenset(
    {
        "v3d",
        "vc4-drm",
        "vc4",
        "panfrost",
        "panthor",
        "lima",
        "etnaviv",
        "rockchip",
        "meson",
        "sun4i-drm",
        "tegra",
    }
)

_DRM_NODE_RE = re.compile(r"^(?:renderD\d+|card\d+)$")
_RENDER_NODE_RE = re.compile(r"^renderD\d+$")
_CPUINFO_MODEL_RE = re.compile(r"^model\s*:\s*(.+)$", re.IGNORECASE)
_PI_500_RE = re.compile(r"\bpi\s*500\b", re.IGNORECASE)
_PI_400_RE = re.compile(r"\bpi\s*400\b", re.IGNORECASE)

_V4L2_DECODER_TOKENS: tuple[str, ...] = (
    "decode",
    "dec",
    "codec",
    "vdec",
    "mfc",
    "venus",
    "cedrus",
    "hantro",
    "rkvdec",
)
_V4L2_NON_DECODER_RE = re.compile(r"(?:^|[-_\s])(encode|enc|isp|image_fx|capture)(?:$|[-_\s])")
_V4L2_EXPLICIT_DEC_RE = re.compile(r"(?:^|[-_\s])dec(?:ode|oder)?(?:$|[-_\s])")
_V4L2_STATEFUL_M2M_TOKENS: tuple[str, ...] = (
    "bcm2835-codec-decode",
    "rkvdec",
    "meson-vdec",
    "venus",
    "s5p-mfc",
    "cedrus",
    "hantro",
    "v4l2m2m",
    "m2m-dec",
    "m2m_dec",
)

_VENDOR_PRIORITY: dict[str, int] = {
    "nvidia": 0,
    "intel": 1,
    "amd": 2,
    "arm": 3,
    "virtual": 4,
    "": 5,
}


def _read_text_first_line(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="ignore").replace("\x00", "")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
    except Exception:
        return ""
    return ""


def _read_uevent_driver(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if line.startswith("DRIVER="):
                return line.split("=", 1)[1].strip()
    except Exception:
        return ""
    return ""


def host_model(
    *,
    model_paths: tuple[Path, ...] = (
        Path("/proc/device-tree/model"),
        Path("/sys/firmware/devicetree/base/model"),
    ),
    cpuinfo_path: Path = Path("/proc/cpuinfo"),
) -> str:
    """Return the hardware board/device-tree model string, or '' if unavailable."""
    for candidate in model_paths:
        try:
            if candidate.is_file():
                txt = (
                    candidate.read_text(encoding="utf-8", errors="ignore")
                    .replace("\x00", "")
                    .strip()
                )
                if txt:
                    return txt
        except Exception:
            continue

    try:
        if cpuinfo_path.is_file():
            for line in cpuinfo_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                match = _CPUINFO_MODEL_RE.match(line)
                if not match:
                    continue
                val = match.group(1).strip()
                # x86 /proc/cpuinfo emits numeric CPU model IDs (e.g. "model : 142")
                # rather than a board/SBC model string.
                if val and not val.isdigit():
                    return val
    except Exception:
        pass
    return ""


def pi_generation(
    model: str | None = None,
    *,
    override: int | str | None = None,
) -> int | None:
    """Return the Raspberry Pi generation (3, 4, or 5) or None for non-Pi hosts."""
    if override is not None:
        raw = str(override).strip()
        if raw in ("3", "4", "5"):
            return int(raw)

    text = (model if model is not None else host_model()).lower()
    if not text:
        return None
    if (
        "raspberry pi 5" in text
        or "compute module 5" in text
        or bool(_PI_500_RE.search(text))
    ):
        return 5
    if (
        "raspberry pi 4" in text
        or "compute module 4" in text
        or bool(_PI_400_RE.search(text))
    ):
        return 4
    if "raspberry pi 3" in text or "compute module 3" in text or "zero 2" in text:
        return 3
    if "raspberry pi" in text:
        return 4
    return None


def _classify_gpu_vendor(vendor_id: str, driver: str) -> str:
    low_vendor = (vendor_id or "").strip().lower()
    low_driver = (driver or "").strip().lower()
    if low_vendor in _PCI_VENDOR_MAP:
        return _PCI_VENDOR_MAP[low_vendor]
    if low_driver in _VIRTUAL_DRM_DRIVERS:
        return "virtual"
    if low_driver in _ARM_DRM_DRIVERS:
        return "arm"
    if low_driver in ("i915", "xe"):
        return "intel"
    if low_driver in ("amdgpu", "radeon"):
        return "amd"
    if low_driver in ("nvidia", "nvidia-drm", "nouveau"):
        return "nvidia"
    return ""


def probe_gpu_topology(
    *,
    drm_root: Path = Path("/sys/class/drm"),
    v4l2_root: Path = Path("/sys/class/video4linux"),
    dev_root: Path = Path("/dev"),
    proc_nvidia: Path = Path("/proc/driver/nvidia/version"),
) -> dict[str, Any]:
    """Inspect sysfs/devfs GPU, NVIDIA runtime, and V4L2 decoder nodes without subprocesses."""
    gpu_devices: list[dict[str, str]] = []
    render_nodes: list[str] = []
    seen_render_nodes: set[str] = set()

    try:
        if drm_root.is_dir():
            for entry in sorted(drm_root.iterdir(), key=lambda p: p.name):
                name = entry.name
                if not _DRM_NODE_RE.match(name):
                    continue
                dev_dir = entry / "device"
                vendor_id = _read_text_first_line(dev_dir / "vendor").lower()
                device_id = _read_text_first_line(dev_dir / "device").lower()
                driver = _read_uevent_driver(dev_dir / "uevent")
                vendor = _classify_gpu_vendor(vendor_id, driver)
                dev_entry = {
                    "node": name,
                    "vendor_id": vendor_id,
                    "device_id": device_id,
                    "driver": driver,
                    "vendor": vendor,
                }
                if _RENDER_NODE_RE.match(name):
                    render_path = dev_root / "dri" / name
                    if render_path.exists():
                        path_str = str(render_path)
                        dev_entry["render_node"] = path_str
                        if path_str not in seen_render_nodes:
                            seen_render_nodes.add(path_str)
                            render_nodes.append(path_str)
                gpu_devices.append(dev_entry)
    except Exception:
        pass

    try:
        dri_dir = dev_root / "dri"
        if dri_dir.is_dir():
            for entry in sorted(dri_dir.iterdir(), key=lambda p: p.name):
                if _RENDER_NODE_RE.match(entry.name):
                    path_str = str(entry)
                    if path_str not in seen_render_nodes:
                        seen_render_nodes.add(path_str)
                        render_nodes.append(path_str)
    except Exception:
        pass

    # /proc can reveal the host driver even in a container without NVIDIA
    # passthrough. Require a controller and at least one exposed GPU.
    try:
        has_nvidia_runtime = (dev_root / "nvidiactl").exists() and any(
            dev_root.glob("nvidia[0-9]*")
        )
    except OSError:
        has_nvidia_runtime = False

    vendors = {d["vendor"] for d in gpu_devices if d.get("vendor")}
    is_virtual_only = vendors == {"virtual"} and not has_nvidia_runtime

    # Only rank NVIDIA above Intel/AMD when NVIDIA container/driver runtime
    # nodes are actually exposed inside this environment; otherwise a hybrid
    # iGPU+dGPU host without NVIDIA CDI still uses its Intel/AMD render node.
    visible_vaapi = {
        d["vendor"] for d in gpu_devices
        if d.get("render_node") and d.get("vendor") in {"intel", "amd"}
    }
    candidate_vendors = visible_vaapi or {v for v in vendors if v != "nvidia"}
    if has_nvidia_runtime:
        candidate_vendors.add("nvidia")
    elif not (candidate_vendors - {"virtual"}) and ("nvidia" in vendors or proc_nvidia.is_file()):
        candidate_vendors.add("nvidia")
    if candidate_vendors:
        gpu_vendor = min(candidate_vendors, key=lambda v: _VENDOR_PRIORITY.get(v, 99))
    else:
        gpu_vendor = ""

    v4l2_set: set[str] = set()
    try:
        if v4l2_root.is_dir():
            for entry in sorted(v4l2_root.iterdir(), key=lambda p: p.name):
                if not entry.name.startswith("video"):
                    continue
                if not (dev_root / entry.name).exists():
                    continue
                name = _read_text_first_line(entry / "name")
                if not name:
                    continue
                low = name.lower()
                if any(tok in low for tok in _V4L2_DECODER_TOKENS):
                    if _V4L2_NON_DECODER_RE.search(low) and not _V4L2_EXPLICIT_DEC_RE.search(low):
                        continue
                    v4l2_set.add(name)
    except Exception:
        pass

    v4l2_decoders = sorted(v4l2_set)
    has_v4l2m2m_decode = any(
        any(tok in dec.lower() for tok in _V4L2_STATEFUL_M2M_TOKENS)
        for dec in v4l2_decoders
    )

    return {
        "gpu_vendor": gpu_vendor,
        "gpu_devices": gpu_devices,
        "is_virtual_only": is_virtual_only,
        "has_nvidia_runtime": has_nvidia_runtime,
        "v4l2_decoders": v4l2_decoders,
        "has_v4l2m2m_decode": has_v4l2m2m_decode,
        "render_nodes": sorted(render_nodes),
    }


def hardware_hotplug_fingerprint(
    *,
    drm_root: Path = Path("/sys/class/drm"),
    snd_root: Path = Path("/dev/snd"),
    dri_root: Path = Path("/dev/dri"),
) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...], tuple[str, ...]]:
    """Cheap pure-filesystem fingerprint that changes on display/audio/GPU hotplug."""
    drm_entries: list[tuple[str, str]] = []
    try:
        for name in sorted(os.listdir(drm_root)):
            # Connector names contain a dash. Skip card/render nodes and
            # read status directly without a chain of stat calls.
            if "-" not in name:
                continue
            try:
                with (drm_root / name / "status").open(encoding="utf-8", errors="ignore") as f:
                    drm_entries.append((name, f.readline().strip()))
            except OSError:
                continue
    except OSError:
        pass

    def names(root):
        try:
            return sorted(os.listdir(root))
        except OSError:
            return []

    snd_entries = names(snd_root)
    dri_entries = names(dri_root)
    return (tuple(drm_entries), tuple(snd_entries), tuple(dri_entries))
