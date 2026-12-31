# SPDX-License-Identifier: GPL-3.0-only
"""Startup-only desktop GPU verification and automatic mpv options."""

from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import shlex
import shutil
from typing import Any

from . import gpu_probe
from .mpv_options import canonical_mpv_flag

# Published once before the workers start. A profile refresh may discard stale
# evidence, but must never launch a decode job on behalf of an HTTP request.
_result: tuple[str, dict[str, Any]] | None = None


def _manual_selection() -> bool:
    if os.getenv("RELAYTV_MPV_HWDEC", "").strip():
        return True
    for key in (
        "MPV_ARGS",
        "MPV_EXTRA_ARGS",
        "RELAYTV_QT_SHELL_MPV_ARGS",
        "RELAYTV_QT_EXTERNAL_MPV_ARGS",
    ):
        try:
            tokens = shlex.split(os.getenv(key, ""))
        except ValueError:
            return True
        if any(
            canonical_mpv_flag(t)
            in {
                "--hwdec",
                "--hwdec-codecs",
                "--vaapi-device",
                "--cuda-decode-device",
                "--hwdec-add",
                "--hwdec-append",
                "--hwdec-set",
                "--hwdec-pre",
                "--hwdec-clr",
                "--hwdec-del",
                "--hwdec-remove",
            }
            for t in tokens
        ):
            return True
    return False


def _driver_identity(backend: str) -> tuple:
    return _container_identity(
        backend, gpu_probe.PROBE_CLIPS_DIR, os.getenv("PATH", ""),
        os.getenv("LD_LIBRARY_PATH", ""), os.getenv("LIBVA_DRIVERS_PATH", ""),
    )


@lru_cache(maxsize=8)
def _container_identity(backend: str, clips: Path, path: str, ld_path: str, va_path: str) -> tuple:
    """Libraries and probe clips are fixed for the container lifetime."""
    lib = Path("/usr/lib/x86_64-linux-gnu")
    files = [
        Path(shutil.which("mpv", path=path) or "/usr/bin/mpv"),
        *lib.glob("libavcodec.so.*"),
        *lib.glob("libmpv.so.*"),
        *clips.glob("*.mkv"),
    ]
    search = [Path(d) for d in ld_path.split(":") if d.startswith("/")]
    identity = []
    if backend == "nvdec":
        for directory in [lib, Path("/usr/lib64"), Path("/usr/local/nvidia/lib64"), *search]:
            files.extend([directory / "libnvcuvid.so.1", directory / "libcuda.so.1"])
        root = Path("/proc/driver/nvidia")
        for path in [root / "version", *sorted(root.glob("gpus/*/information"))]:
            try:
                identity.append(path.read_text(errors="replace"))
            except OSError:
                pass
    else:
        drivers = va_path.split(":")
        for directory in [lib / "dri", *(Path(d) for d in drivers if d.startswith("/"))]:
            files.extend(directory.glob("*_drv_video.so"))
        for directory in [lib, *search]:
            files.extend(directory.glob("libva*.so.*"))
    for path in sorted(files):
        try:
            info = path.stat()
            identity.append((str(path), info.st_size, info.st_mtime_ns))
        except OSError:
            pass
    return tuple(identity)


def _device_access(backend: str, node: str) -> list[tuple[str, bool]]:
    # The same volume can survive a Compose change that drops a render
    # group or exposes a different subset of the host's GPUs.
    devices = [Path(node)]
    if backend == "nvdec":
        devices = [Path("/dev/nvidiactl"), *sorted(Path("/dev").glob("nvidia[0-9]*"))]
    return [(str(device), os.access(device, os.R_OK | os.W_OK)) for device in devices]


def _fingerprint(topology: dict, backend: str, node: str) -> str:
    # Only the digest is saved. Include the actual driver and image build so
    # changing the host stack or replacing a local build invalidates the cache.
    data = [
        backend,
        node,
        topology.get("gpu_devices"),
        platform.release(),
        _driver_identity(backend),
        _device_access(backend, node),
        os.getenv("RELAYTV_IMAGE_REVISION"),
        os.getenv("RELAYTV_IMAGE_VERSION"),
        os.getenv("RELAYTV_IMAGE_CREATED"),
        os.getenv("LIBVA_DRIVER_NAME"),
        os.getenv("LIBVA_DRIVERS_PATH"),
        os.getenv("LD_LIBRARY_PATH"),
        os.getenv("NVIDIA_VISIBLE_DEVICES"),
        os.getenv("NVIDIA_DRIVER_CAPABILITIES"),
        os.getenv("CUDA_VISIBLE_DEVICES"),
    ]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def describe(arch: str, topology: dict, node: str, *, startup: bool = False) -> dict:
    global _result
    info = {"backend": "", "codecs": {}, "cached": False, "status": "unavailable"}
    if arch.lower() not in {"x86_64", "amd64"} or topology.get("is_virtual_only"):
        return info
    vendor = topology.get("gpu_vendor")
    if vendor == "nvidia" and topology.get("has_nvidia_runtime"):
        backend, node = "nvdec", ""
    elif vendor in {"intel", "amd"} and node:
        backend = "vaapi"
    else:
        return info
    info["backend"] = backend
    if _manual_selection():
        return {**info, "status": "disabled"}
    key = _fingerprint(topology, backend, node)
    if startup:
        from . import state

        try:
            result = gpu_probe.verify(
                backend=backend,
                render_node=node,
                fingerprint=key,
                cache_dir=Path(state.STATE_DIR),
            )
        except Exception:
            logging.getLogger(__name__).exception("GPU verification failed for %s", backend)
            result = info
        _result = (key, result)
    snapshot = _result
    if snapshot is None or snapshot[0] != key:
        return {**info, "status": "pending"}
    return {**snapshot[1], "render_node": node} if node else snapshot[1]


def mpv_options(info: dict) -> list[str]:
    backend = info.get("backend")
    if backend not in {"vaapi", "nvdec"} or info.get("status") not in {"verified", "partial"}:
        return []
    if _manual_selection():
        return []
    codecs = info["codecs"]
    # mpv has one allowlist entry for both HEVC profiles. Keep software
    # fallback enabled for unsupported profiles and stream-specific failures.
    enabled = [
        c
        for c in ("h264", "hevc", "vp9", "av1")
        if codecs.get(c) or (c == "hevc" and codecs.get("hevc10"))
    ]
    if not enabled:
        return []
    # Preserve mpv's default eligibility for codecs outside the probe matrix.
    enabled.extend(("vc1", "vp8", "prores"))
    args = [f"--hwdec={backend},{backend}-copy", "--hwdec-codecs=" + ",".join(enabled)]
    if backend == "vaapi" and info.get("render_node"):
        args.append("--vaapi-device=" + info["render_node"])
    return args
