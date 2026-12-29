# SPDX-License-Identifier: GPL-3.0-only
import copy
import os
from pathlib import Path
import platform
import re
import subprocess
import threading
import time
from typing import Any

from . import devices, gpu_decode, host_topology
from .config import env_bool as _env_bool

_CACHE_LOCK = threading.Lock()
_REFRESH_COND = threading.Condition(_CACHE_LOCK)
_CACHE_TS = 0.0
_CACHE_KEY: tuple[Any, ...] | None = None
_CACHE_PROFILE: dict[str, Any] | None = None
_REFRESH_IN_PROGRESS = False
_REFRESH_GENERATION = 0

_DRI_LIB_ROOT = Path("/usr/lib")
_VULKAN_ICD_DIRS: tuple[Path, ...] = (
    Path("/usr/share/vulkan/icd.d"),
    Path("/etc/vulkan/icd.d"),
)
_FB_SYSFS_CANDIDATES: tuple[str, ...] = (
    "/sys/class/graphics/fb0/mode",
    "/sys/class/graphics/fb1/mode",
    "/sys/class/graphics/fb0/modes",
    "/sys/class/graphics/fb1/modes",
)

_FFMPEG_DECODER_LINE_RE = re.compile(r"^\s*[VAS\.][A-Z\.]{5}\s+([A-Za-z0-9_]+)\b")


def _cache_ttl_sec() -> float:
    raw = (os.getenv("RELAYTV_VIDEO_PROFILE_TTL_SEC") or "300").strip()
    try:
        ttl = float(raw)
        return max(0.0, ttl)
    except Exception:
        return 300.0


def invalidate_cache() -> None:
    global _CACHE_TS, _CACHE_KEY
    with _REFRESH_COND:
        # A display settings change forces rediscovery on the next profile
        # read, but an immediate player launch still needs the startup result.
        _CACHE_TS = 0.0
        _CACHE_KEY = None


def reset_cache_for_tests() -> None:
    global _CACHE_PROFILE
    invalidate_cache()
    with _REFRESH_COND:
        _CACHE_PROFILE = None


def _run(argv: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, text=True, capture_output=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", "not found")
    except Exception as e:
        return subprocess.CompletedProcess(argv, 1, "", str(e))


def _parse_mode_dims(mode: str) -> tuple[int, int] | None:
    m = re.match(r"^\s*(\d+)x(\d+)", str(mode or "").strip().lower())
    if not m:
        return None
    try:
        return int(m.group(1)), int(m.group(2))
    except Exception:
        return None


def _normalize_mode_string(mode: str) -> str:
    parsed = _parse_mode_dims(mode)
    if not parsed:
        return str(mode or "").strip()
    w, h = parsed
    return f"{w}x{h}"


def _configured_drm_connector() -> str:
    try:
        from . import state

        settings = state.get_settings()
        if isinstance(settings, dict):
            val = str(settings.get("drm_connector") or "").strip()
            if val:
                return val
    except Exception:
        pass
    return ""


def _configured_drm_mode() -> str:
    try:
        from . import state

        settings = state.get_settings()
        if isinstance(settings, dict):
            val = str(settings.get("drm_mode") or "").strip()
            if val:
                return val
    except Exception:
        pass
    return ""


def _display_active_mode_from_sysfs(
    candidates: tuple[str, ...] | None = None,
) -> tuple[str, int | None]:
    for candidate in candidates or _FB_SYSFS_CANDIDATES:
        try:
            if not os.path.exists(candidate):
                continue
            with open(candidate, "r", encoding="utf-8", errors="ignore") as fh:
                for raw in fh.read().splitlines():
                    line = str(raw or "").strip()
                    if not line:
                        continue
                    parsed = _parse_mode_dims(line)
                    if not parsed and ":" in line:
                        parsed = _parse_mode_dims(line.split(":", 1)[1])
                    if not parsed:
                        continue
                    w, h = parsed
                    return f"{w}x{h}", int(h)
        except Exception:
            continue
    return "", None


def _connector_matches_preference(conn: dict[str, Any], preferred_connector: str) -> bool:
    pref = (preferred_connector or "").strip().lower()
    if not pref:
        return False
    conn_name = str(conn.get("connector") or "").strip().lower()
    sys_name = str(conn.get("sys_name") or "").strip().lower()
    if conn_name and conn_name == pref:
        return True
    if sys_name and (sys_name == pref or sys_name.endswith(f"-{pref}")):
        return True
    return False


def _select_connector_mode(modes: list[Any]) -> tuple[str, int, int] | None:
    parsed_modes: list[tuple[int, int, str, int]] = []
    for idx, raw_mode in enumerate(modes):
        mode_str = str(raw_mode or "").strip()
        parsed = _parse_mode_dims(mode_str)
        if not parsed:
            continue
        w, h = parsed
        if w > 0 and h > 0:
            parsed_modes.append((w, h, mode_str, idx))
    if not parsed_modes:
        return None

    max_h = max(h for _w, h, _m, _i in parsed_modes)
    at_max = [entry for entry in parsed_modes if entry[1] == max_h]
    has_16_9_at_max = any(w * 9 == h * 16 for w, h, _m, _i in at_max)

    # modes[0] is the kernel's EDID preferred mode. Keep it when it reaches the
    # connector's max height, except prefer 16:9 UHD (3840x2160) over DCI 4096x2160
    # when both share the same height.
    first_w, first_h, first_mode, _first_idx = parsed_modes[0]
    if first_h == max_h and not (first_w == 4096 and first_h == 2160 and has_16_9_at_max):
        return first_mode, first_w, first_h

    best = max(
        at_max,
        key=lambda entry: (
            1 if (entry[0] * 9 == entry[1] * 16) else 0,
            -entry[3],
            entry[0],
        ),
    )
    return best[2], best[0], best[1]


def _display_cap_from_drm(
    connectors: list[dict[str, Any]],
    preferred_connector: str = "",
) -> tuple[str, str, int | None]:
    connected = [
        conn
        for conn in connectors
        if str(conn.get("status") or "").strip().lower() == "connected"
    ]
    if not connected:
        return "", "", None

    candidates = connected
    if (preferred_connector or "").strip():
        matched = [
            conn for conn in connected if _connector_matches_preference(conn, preferred_connector)
        ]
        if matched:
            candidates = matched

    best_connector = ""
    best_mode = ""
    best_height = -1
    best_is_16_9 = -1
    best_width = -1

    for conn in candidates:
        selected = _select_connector_mode(list(conn.get("modes") or []))
        if not selected:
            continue
        mode_str, w, h = selected
        is_16_9 = 1 if (w * 9 == h * 16) else 0
        if (
            (h > best_height)
            or (h == best_height and is_16_9 > best_is_16_9)
            or (h == best_height and is_16_9 == best_is_16_9 and w > best_width)
        ):
            best_height = h
            best_is_16_9 = is_16_9
            best_width = w
            best_mode = mode_str
            best_connector = str(conn.get("connector") or conn.get("sys_name") or "").strip()

    if best_height <= 0:
        return "", "", None
    return best_connector, best_mode, int(best_height)


def _ffmpeg_hwaccels() -> list[str]:
    p = _run(["ffmpeg", "-hide_banner", "-hwaccels"], timeout=2.5)
    txt = "\n".join([p.stdout or "", p.stderr or ""])
    known = {
        "vdpau",
        "cuda",
        "vaapi",
        "qsv",
        "drm",
        "opencl",
        "vulkan",
        "videotoolbox",
        "dxva2",
        "d3d11va",
        "mediacodec",
        "v4l2m2m",
    }
    out: list[str] = []
    for ln in txt.splitlines():
        k = ln.strip().lower()
        if k in known and k not in out:
            out.append(k)
    return out


def _ffmpeg_decoders() -> set[str]:
    p = _run(["ffmpeg", "-hide_banner", "-decoders"], timeout=2.5)
    if p.returncode != 0:
        return set()
    txt = "\n".join([p.stdout or "", p.stderr or ""])
    out: set[str] = set()
    for ln in txt.splitlines():
        m = _FFMPEG_DECODER_LINE_RE.match(ln)
        if m:
            out.add(m.group(1).strip().lower())
    return out


def _parse_vainfo_driver(txt: str) -> str:
    for raw in txt.splitlines():
        line = raw.strip()
        low = line.lower()
        if "driver version:" not in low:
            continue
        summary = line.split(":", 1)[1].strip() if ":" in line else line
        # Handle "vainfo: Driver version: ..." where the first ":" is after "vainfo".
        idx = low.find("driver version:")
        if idx >= 0:
            summary = line[idx + len("driver version:") :].strip()
        low_summary = summary.lower()
        if "ihd" in low_summary:
            return "iHD"
        if "i965" in low_summary:
            return "i965"
        if "radeonsi" in low_summary or "mesa gallium" in low_summary:
            return "radeonsi"
        if summary:
            return summary
    return ""


def _dri_driver_so_names(lib_root: Path | None = None) -> set[str]:
    root = lib_root if lib_root is not None else _DRI_LIB_ROOT
    names: set[str] = set()
    try:
        if not root.is_dir():
            return names
        for pattern in ("*/dri/*.so", "dri/*.so"):
            for path in root.glob(pattern):
                names.add(path.name)
    except Exception:
        return names
    return names


def _probe_vainfo(
    render_node: str,
    *,
    gpu_vendor: str = "",
    dri_lib_root: Path | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "usable": False,
        "driver": "",
        "av1": False,
        "hevc_10bit": False,
        "vp9": False,
    }
    if not (render_node or "").strip():
        return result

    p = _run(["vainfo", "--display", "drm", "--device", render_node], timeout=2.5)
    txt = "\n".join([p.stdout or "", p.stderr or ""])
    if p.returncode == 0 and "VAEntrypointVLD" in txt:
        lines = txt.splitlines()
        result["usable"] = True
        result["driver"] = _parse_vainfo_driver(txt)
        result["av1"] = any("VAProfileAV1" in ln and "VAEntrypointVLD" in ln for ln in lines)
        result["hevc_10bit"] = any(
            "VAProfileHEVCMain10" in ln and "VAEntrypointVLD" in ln for ln in lines
        )
        result["vp9"] = any("VAProfileVP9" in ln and "VAEntrypointVLD" in ln for ln in lines)
        return result

    missing = p.returncode == 127 or "not found" in (p.stderr or "").lower()
    if not missing:
        return result

    so_names = _dri_driver_so_names(dri_lib_root)
    vendor = (gpu_vendor or "").strip().lower()
    if vendor in ("intel", ""):
        if "iHD_drv_video.so" in so_names:
            return {
                "usable": True,
                "driver": "iHD",
                "av1": False,
                "hevc_10bit": True,
                "vp9": False,
            }
        if "i965_drv_video.so" in so_names:
            return {
                "usable": True,
                "driver": "i965",
                "av1": False,
                "hevc_10bit": False,
                "vp9": False,
            }
        if vendor == "intel":
            return result
    if vendor in ("amd", ""):
        if "radeonsi_drv_video.so" in so_names:
            return {
                "usable": True,
                "driver": "radeonsi",
                "av1": False,
                "hevc_10bit": True,
                "vp9": False,
            }
    return result


def _has_libvpl(lib_root: Path | None = None) -> bool:
    root = lib_root if lib_root is not None else _DRI_LIB_ROOT
    try:
        if not root.is_dir():
            return False
        for pattern in ("*/libvpl.so*", "libvpl.so*", "*/libmfx*.so*", "libmfx*.so*"):
            if any(root.glob(pattern)):
                return True
    except Exception:
        return False
    return False


def _has_vulkan_icd(gpu_vendor: str, icd_dirs: tuple[Path, ...] | None = None) -> bool:
    vendor = (gpu_vendor or "").strip().lower()
    if vendor not in ("intel", "amd", "nvidia"):
        return False
    tokens = {
        "intel": ("intel", "anv"),
        "amd": ("radeon", "amd"),
        "nvidia": ("nvidia",),
    }[vendor]
    for directory in icd_dirs or _VULKAN_ICD_DIRS:
        try:
            if not directory.is_dir():
                continue
            for entry in directory.glob("*.json"):
                low = entry.name.lower()
                if "lvp" in low or "swiftshader" in low:
                    continue
                if any(tok in low for tok in tokens):
                    return True
        except Exception:
            continue
    return False


def _filter_hwaccels(
    raw_hwaccels: list[str],
    *,
    decoders: set[str],
    topology: dict[str, Any],
    vainfo: dict[str, Any],
    has_dri: bool,
) -> list[str]:
    is_virtual_only = bool(topology.get("is_virtual_only"))
    has_nvidia_runtime = bool(topology.get("has_nvidia_runtime"))
    has_v4l2m2m_decode = bool(topology.get("has_v4l2m2m_decode"))
    gpu_vendor = str(topology.get("gpu_vendor") or "").strip().lower()

    if is_virtual_only and not has_nvidia_runtime and not has_v4l2m2m_decode:
        return []

    filtered: list[str] = []
    for raw in raw_hwaccels:
        accel = str(raw or "").strip().lower()
        if not accel or accel in filtered:
            continue
        if accel == "opencl":
            continue
        if accel in ("cuda", "vdpau"):
            if has_nvidia_runtime:
                filtered.append(accel)
            continue
        if accel == "qsv":
            if (
                gpu_vendor == "intel"
                and bool(vainfo.get("usable"))
                and (str(vainfo.get("driver") or "") == "iHD" or _has_libvpl())
            ):
                filtered.append(accel)
            continue
        if accel == "vaapi":
            if bool(vainfo.get("usable")):
                filtered.append(accel)
            continue
        if accel == "drm":
            if has_dri and not is_virtual_only:
                filtered.append(accel)
            continue
        if accel == "vulkan":
            if (
                has_dri
                and not is_virtual_only
                and gpu_vendor in ("intel", "amd", "nvidia")
                and _has_vulkan_icd(gpu_vendor)
            ):
                filtered.append(accel)
            continue
        if accel == "v4l2m2m":
            if has_v4l2m2m_decode and ("h264_v4l2m2m" in decoders or not decoders):
                filtered.append(accel)
            continue
        filtered.append(accel)

    if (
        has_v4l2m2m_decode
        and ("h264_v4l2m2m" in decoders or not decoders)
        and "v4l2m2m" not in filtered
    ):
        filtered.append("v4l2m2m")

    return filtered


def _decode_profile(
    arch: str,
    has_dri: bool,
    hwaccels: list[str],
    *,
    gpu_vendor: str = "",
) -> str:
    machine = (arch or "").lower()
    accel = {a.lower() for a in hwaccels}
    vendor = (gpu_vendor or "").strip().lower()
    if machine in ("aarch64", "arm64"):
        return "arm_safe"
    if vendor == "nvidia" and "cuda" in accel:
        return "nvidia_cuda"
    if not has_dri:
        return "software"
    if vendor == "virtual":
        return "software"
    if vendor == "nvidia":
        if "vulkan" in accel:
            return "vulkan_generic"
        return "software"
    if vendor == "amd":
        if "vaapi" in accel:
            return "vaapi_generic"
        if "vulkan" in accel:
            return "vulkan_generic"
        return "software"
    if machine in ("x86_64", "amd64") and "qsv" in accel:
        return "intel_amd64_qsv"
    if machine in ("x86_64", "amd64") and "vaapi" in accel:
        return "intel_amd64_vaapi"
    if "cuda" in accel:
        return "nvidia_cuda"
    if "vaapi" in accel:
        return "vaapi_generic"
    if "vulkan" in accel:
        return "vulkan_generic"
    return "software"


def _host_model() -> str:
    return host_topology.host_model()


def _pi_generation(model: str | None = None) -> int | None:
    raw = (os.getenv("RELAYTV_PI_GENERATION") or "").strip()
    target_model = model if model is not None else _host_model()
    return host_topology.pi_generation(target_model, override=raw or None)


def _av1_allowed(arch: str, av1_paths: list[str], *, model: str | None = None) -> bool:
    env = os.getenv("RELAYTV_VIDEO_PROFILE_ALLOW_AV1")
    if env is not None and str(env).strip() != "":
        return _env_bool("RELAYTV_VIDEO_PROFILE_ALLOW_AV1", False)
    machine = (arch or "").lower()
    if machine in ("aarch64", "arm64"):
        gen = _pi_generation(model)
        if gen == 5:
            return bool(av1_paths)
        return False
    return bool(av1_paths)


def _env_display_cap() -> int | None:
    try:
        return max(1, int(os.getenv("RELAYTV_DISPLAY_CAP_HEIGHT", "")))
    except ValueError:
        return None


def playback_display_cap_height(settings: dict[str, Any]) -> int | None:
    """Use current overrides or the published display probe, without blocking on discovery."""
    env_cap = _env_display_cap()
    if env_cap is not None:
        return env_cap
    mode = str(settings.get("drm_mode") or "").strip()
    if dims := _parse_mode_dims(mode):
        return max(1, dims[1])
    connector = str(settings.get("drm_connector") or "").strip()
    with _CACHE_LOCK:
        if _CACHE_KEY is not None and _CACHE_KEY[0] == (connector, mode, env_cap):
            return (_CACHE_PROFILE or {}).get("display_cap_height")
    return None


def _cache_key(settings_snapshot=None) -> tuple[Any, ...]:
    from . import state

    settings = state.get_settings() if settings_snapshot is None else settings_snapshot
    connector = str(settings.get("drm_connector") or "").strip()
    mode = str(settings.get("drm_mode") or "").strip()
    return (
        (connector, mode, _env_display_cap()),
        (os.getenv("RELAYTV_VIDEO_PROFILE_ALLOW_AV1") or "").strip(),
        (os.getenv("RELAYTV_PI_GENERATION") or "").strip(),
        host_topology.hardware_hotplug_fingerprint(),
        host_topology.ObjIdentityToken(_run),
        host_topology.ObjIdentityToken(devices.list_drm_connectors),
        host_topology.ObjIdentityToken(host_topology.probe_gpu_topology),
        host_topology.ObjIdentityToken(host_topology.host_model),
        host_topology.ObjIdentityToken(_display_active_mode_from_sysfs),
        host_topology.ObjIdentityToken(_probe_vainfo),
        host_topology.ObjIdentityToken(_build_profile),
    )


def _select_vainfo_render_node(
    gpu_devices: list[dict[str, Any]],
    render_nodes: list[str],
    gpu_vendor: str,
) -> str:
    if gpu_vendor in ("intel", "amd"):
        for dev in gpu_devices:
            rn = str(dev.get("render_node") or "").strip()
            if rn and str(dev.get("vendor") or "").strip().lower() == gpu_vendor:
                return rn
        if any(dev.get("render_node") for dev in gpu_devices):
            return ""
    for dev in gpu_devices:
        rn = str(dev.get("render_node") or "").strip()
        if rn and str(dev.get("vendor") or "").strip().lower() not in ("virtual", ""):
            return rn
    return render_nodes[0] if render_nodes else ""


def _build_profile(*, startup: bool = False) -> dict[str, Any]:
    arch = (platform.machine() or "").strip() or "unknown"
    topology = host_topology.probe_gpu_topology()
    gpu_vendor = str(topology.get("gpu_vendor") or "").strip().lower()
    is_virtual_only = bool(topology.get("is_virtual_only"))
    gpu_devices = list(topology.get("gpu_devices") or [])
    render_nodes = list(topology.get("render_nodes") or [])
    has_render_node = bool(render_nodes)
    has_dri = os.path.exists("/dev/dri") or has_render_node
    render_node = _select_vainfo_render_node(gpu_devices, render_nodes, gpu_vendor)

    connectors = devices.list_drm_connectors()
    configured_connector = _configured_drm_connector()
    configured_drm_mode = _configured_drm_mode()
    conn_name, preferred_mode, detected_cap = _display_cap_from_drm(
        connectors, preferred_connector=configured_connector
    )
    active_mode, active_cap = _display_active_mode_from_sysfs()
    conn_mode = preferred_mode
    env_cap = _env_display_cap()

    if detected_cap is not None:
        display_cap_height: int | None = int(detected_cap)
        display_cap_source = "drm"
    elif active_cap is not None:
        conn_mode = _normalize_mode_string(active_mode)
        display_cap_height = int(active_cap)
        display_cap_source = "active_mode"
    else:
        display_cap_height = None
        display_cap_source = "unknown"

    if configured_drm_mode:
        parsed_drm_mode = _parse_mode_dims(configured_drm_mode)
        if parsed_drm_mode:
            conn_mode = f"{parsed_drm_mode[0]}x{parsed_drm_mode[1]}"
            display_cap_height = max(1, int(parsed_drm_mode[1]))
            display_cap_source = "drm_mode"

    if env_cap is not None:
        display_cap_height = env_cap
        display_cap_source = "env"

    raw_hwaccels = _ffmpeg_hwaccels()
    decoders = _ffmpeg_decoders()
    probe_vaapi = bool(
        render_node
        and not is_virtual_only
        and (
            gpu_vendor in ("intel", "amd", "")
            or (gpu_vendor == "nvidia" and not bool(topology.get("has_nvidia_runtime")))
        )
    )
    if probe_vaapi:
        vainfo = _probe_vainfo(render_node, gpu_vendor=gpu_vendor)
    else:
        vainfo = {
            "usable": False,
            "driver": "",
            "av1": False,
            "hevc_10bit": False,
            "vp9": False,
        }

    hwaccels = _filter_hwaccels(
        raw_hwaccels,
        decoders=decoders,
        topology=topology,
        vainfo=vainfo,
        has_dri=has_dri,
    )
    hardware = gpu_decode.describe(arch, topology, render_node, startup=startup)
    # A successful decode is stronger evidence than a missing or broken
    # vainfo utility. Keep the legacy decode profile consistent with it.
    if hardware["status"] in {"verified", "partial"}:
        accel = "cuda" if hardware["backend"] == "nvdec" else "vaapi"
        if accel not in hwaccels:
            hwaccels.append(accel)
    av1_hwdec = hardware["codecs"].get("av1")
    if av1_hwdec is None and (
        hardware["status"] in {"pending", "unavailable"}
        or os.getenv("RELAYTV_MPV_HWDEC", "").strip().lower() == "no"
    ):
        av1_hwdec = False
    av1_paths = [hardware["backend"]] if av1_hwdec else []
    if "libdav1d" in decoders:
        av1_paths.append("libdav1d")
    model = _host_model()
    pi_gen = _pi_generation(model)
    profile = {
        "generated_ts": int(time.time()),
        "arch": arch,
        "has_dri": bool(has_dri),
        "has_render_node": bool(has_render_node),
        "hwaccels": hwaccels,
        "display_connected_connector": conn_name,
        "display_connected_mode": conn_mode,
        "display_preferred_mode": preferred_mode,
        "display_active_mode": _normalize_mode_string(active_mode),
        "display_cap_height": display_cap_height,
        "display_cap_source": display_cap_source,
        "decode_profile": _decode_profile(arch, has_dri, hwaccels, gpu_vendor=gpu_vendor),
        "hardware_decode": hardware,
        "av1_decode_paths": av1_paths,
        "av1_hwdec": av1_hwdec,
        "av1_allowed": _av1_allowed(arch, av1_paths, model=model),
        "pi_generation": pi_gen,
        "pi_hevc_verified": (
            pi_gen == 4
            and "rpi-hevc-dec" in (topology.get("v4l2_decoders") or [])
            and os.getenv("_RELAYTV_PI_HEVC_VERIFIED") == "1"
        ),
        "gpu_vendor": gpu_vendor,
        "gpu_devices": list(topology.get("gpu_devices") or []),
        "v4l2_decoders": list(topology.get("v4l2_decoders") or []),
        "vaapi_driver": str(vainfo.get("driver") or ""),
        "vaapi_hevc_10bit": bool(vainfo.get("hevc_10bit")),
    }
    if profile["pi_hevc_verified"]:
        profile["hardware_decode"] = {
            "backend": "drm", "status": "verified", "cached": False,
            "codecs": {"hevc": True, "hevc10": True},
        }
    return profile


def _get_or_refresh(*, force_refresh: bool, startup: bool = False, settings_snapshot=None) -> dict[str, Any]:
    global _CACHE_TS, _CACHE_KEY, _CACHE_PROFILE, _REFRESH_IN_PROGRESS, _REFRESH_GENERATION
    ttl = _cache_ttl_sec()
    key = _cache_key(settings_snapshot)
    now = time.monotonic()

    with _REFRESH_COND:
        generation = _REFRESH_GENERATION
        while True:
            if (
                not force_refresh
                and _CACHE_PROFILE is not None
                and _CACHE_KEY == key
                and (generation != _REFRESH_GENERATION or (ttl > 0 and now - _CACHE_TS <= ttl))
            ):
                cached = _CACHE_PROFILE
                break
            if not _REFRESH_IN_PROGRESS:
                _REFRESH_IN_PROGRESS = True
                cached = None
                break
            _REFRESH_COND.wait()

    # Published profiles are replaced wholesale. A captured reference remains
    # stable while the next generation builds, even across invalidation.
    if cached is not None:
        return copy.deepcopy(cached)
    computed = False
    try:
        profile = _build_profile(startup=True) if startup else _build_profile()
        snapshot = copy.deepcopy(profile)
        computed = True
    finally:
        with _REFRESH_COND:
            if computed:
                _CACHE_PROFILE = snapshot
                _CACHE_KEY = key
                _CACHE_TS = time.monotonic()
            _REFRESH_IN_PROGRESS = False
            _REFRESH_GENERATION += 1
            _REFRESH_COND.notify_all()
    return copy.deepcopy(snapshot)


def refresh_profile() -> dict[str, Any]:
    return _get_or_refresh(force_refresh=True)


def get_profile(*, force_refresh: bool = False, settings_snapshot=None) -> dict[str, Any]:
    return _get_or_refresh(force_refresh=force_refresh, settings_snapshot=settings_snapshot)


def verified_mpv_options() -> list[str]:
    """Read the published profile without running discovery under player locks."""
    with _CACHE_LOCK:
        info = (_CACHE_PROFILE or {}).get("hardware_decode") or {}
    return gpu_decode.mpv_options(info)


def warm_profile() -> None:
    try:
        _get_or_refresh(force_refresh=True, startup=True)
    except Exception:
        pass


_HDR_VIDEO_RANGES = frozenset(
    {
        "hdr",
        "hdr10",
        "hdr10+",
        "hdr10plus",
        "dovi",
        "dolby vision",
        "dolbyvision",
        "hlg",
        "pq",
        "smpte2084",
        "arib-std-b67",
    }
)
_LEGACY_SW_ONLY_CODECS = frozenset({"vc1", "wmv3", "mpeg2video", "mpeg2"})
_SOFTWARE_HEAVY_CODECS = frozenset({"hevc", "h265", "av1", "av01", "vp9"})
_SOFTWARE_10BIT_HEAVY_CODECS = frozenset({"hevc", "h265", "av1", "av01"})


def _safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value or 0)
    except Exception:
        return default


def _is_hdr_video_range(
    video_range: object,
    codec: str,
    stream_profile: str,
    video_range_type: object = "",
    dv_profile: object = None,
) -> bool:
    if codec in {"dvhe", "dvh1"} or _safe_int(dv_profile) > 0:
        return True
    for raw_range in (video_range, video_range_type):
        vr = str(raw_range or "").strip().lower()
        if (
            vr in _HDR_VIDEO_RANGES
            or ("hdr" in vr and vr != "sdr")
            or "dovi" in vr
            or "dolby" in vr
        ):
            return True
    if "dolby" in stream_profile or "dovi" in stream_profile:
        return True
    return False


PI4_MAX_WIDTH = 1920
PI4_MAX_HEIGHT = 1080
PI4_MAX_FPS = 30
PI4_HIGH_FPS_MAX_HEIGHT = 720
PI4_HIGH_FPS_MAX_FPS = 60


def is_pi4(profile: dict[str, Any]) -> bool:
    return _safe_int(profile.get("pi_generation")) == 4


def _pi_hevc_direct_ok(
    *,
    width: object,
    height: int,
    bit_depth: int,
    fps: object,
    bitrate: int,
    stream_profile: str,
    video_range: object,
    video_range_type: object,
) -> bool:
    try:
        rate = float(fps)
    except (ValueError, TypeError, OverflowError):
        return False
    ranges = {str(value or "").strip().lower() for value in (video_range, video_range_type)}
    ranges.discard("")
    return (
        ranges == {"sdr"}
        and (bit_depth, stream_profile.replace(" ", "")) in {(8, "main"), (10, "main10")}
        and 0 < _safe_int(width) <= PI4_MAX_WIDTH
        and 0 < height <= PI4_MAX_HEIGHT
        and 0 < rate <= PI4_MAX_FPS
        and 0 < bitrate <= 25_000_000
    )


# ``hardware_decode.status`` values that come from a completed decode probe, so
# an explicit ``False`` codec entry means "this codec decodes in software here".
_HWDEC_PROBED_STATUSES = frozenset({"verified", "partial", "failed"})


def hwdec_codec_key(codec: object, bit_depth: object = 0, stream_profile: object = "") -> str:
    """Map a stream codec to its ``hardware_decode.codecs`` key ("" when not tracked)."""
    c = str(codec or "").strip().lower()
    if c in {"h264", "avc", "avc1"}:
        return "h264"
    if c in {"hevc", "h265"}:
        depth = _safe_int(bit_depth)
        sp = str(stream_profile or "").strip().lower().replace(" ", "")
        # The probe covers Main and Main 10 (4:2:0) only; 12-bit and range
        # extensions (Rext, 4:2:2, 4:4:4) stay on the heuristic policy.
        ext_tags = ("rext", "range", "4:2:2", "4:4:4", "422", "444", "12")
        if depth > 10 or any(tag in sp for tag in ext_tags):
            return ""
        return "hevc10" if depth > 8 or "main10" in sp else "hevc"
    if c in {"vp9", "vp09"}:
        return "vp9"
    if c in {"av1", "av01"}:
        return "av1"
    return ""


def verified_hwdec_support(profile: dict[str, Any] | None, codec_key: str) -> bool | None:
    """Return the probed desktop hardware-decode result for ``codec_key``.

    ``None`` means unknown: no probe result, the codec was not probed, or the
    profile is a Pi / ARM / software one whose policy stays heuristic.
    """
    vp = profile if isinstance(profile, dict) else {}
    hw = vp.get("hardware_decode")
    if not codec_key or not isinstance(hw, dict):
        return None
    if str(hw.get("status") or "").strip().lower() not in _HWDEC_PROBED_STATUSES:
        return None
    decode_profile = str(vp.get("decode_profile") or "").strip().lower()
    arch = str(vp.get("arch") or "").strip().lower()
    if (
        decode_profile in {"software", "arm_safe", "rpi_v4l2m2m", ""}
        or vp.get("pi_generation") is not None
        or arch.startswith(("arm", "aarch64"))
    ):
        return None
    codecs = hw.get("codecs")
    value = codecs.get(codec_key) if isinstance(codecs, dict) else None
    return value if isinstance(value, bool) else None


def codec_requires_transcode(
    *,
    video_codec: object = "",
    video_height: object = 0,
    video_width: object = 0,
    video_fps: object = None,
    video_bit_depth: object = 0,
    bitrate_bps: object = 0,
    video_profile_name: object = "",
    video_range: object = "",
    video_range_type: object = "",
    dv_profile: object = None,
    profile: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return ``(requires_transcode, reason)`` for a stream against the device video profile."""
    if profile is None:
        try:
            vp = dict(get_profile() or {})
        except Exception:
            vp = {}
    elif isinstance(profile, dict):
        vp = dict(profile)
    else:
        vp = {}

    codec = str(video_codec or "").strip().lower()
    height = _safe_int(video_height)
    bit_depth = _safe_int(video_bit_depth)
    bitrate = _safe_int(bitrate_bps)
    stream_profile = str(video_profile_name or "").strip().lower()
    dv_prof = _safe_int(dv_profile)

    decode_profile = str(vp.get("decode_profile") or "").strip().lower()
    arch = str(vp.get("arch") or "").strip().lower()
    av1_allowed = bool(vp.get("av1_allowed"))
    raw_pi_gen = vp.get("pi_generation")
    try:
        pi_gen = int(raw_pi_gen) if raw_pi_gen is not None else None
    except Exception:
        pi_gen = None
    display_cap_height = _safe_int(vp.get("display_cap_height"))
    is_constrained_arm = decode_profile in {"arm_safe", "rpi_v4l2m2m"} or (
        decode_profile == "software" and (arch.startswith(("arm", "aarch64")) or pi_gen is not None)
    )

    if codec in {"av1", "av01"} and not av1_allowed:
        return True, "av1_not_allowed"
    if (
        codec in {"av1", "av01"}
        and height > 1080
        and vp.get("av1_hwdec") is False
        and verified_hwdec_support(vp, "av1") is not True
    ):
        return True, "av1_software_high_res"
    if display_cap_height > 0 and height > 0 and height > display_cap_height:
        return True, "exceeds_display_cap"
    if pi_gen == 4:
        if height > PI4_MAX_HEIGHT or _safe_int(video_width) > PI4_MAX_WIDTH:
            return True, "pi4_resolution_limit"
        try:
            if float(video_fps or 0) > PI4_MAX_FPS:
                return True, "pi4_framerate_limit"
        except (TypeError, ValueError, OverflowError):
            pass  # Missing or malformed rates leave the existing codec checks in force.
    if (
        is_constrained_arm
        and codec in {"h264", "avc", "avc1"}
        and (bit_depth > 8 or "high 10" in stream_profile or stream_profile == "high10")
    ):
        return True, "h264_10bit_unsupported"
    if decode_profile in {"software", "arm_safe"} and codec in _LEGACY_SW_ONLY_CODECS:
        return True, "legacy_codec_unsupported"
    if _is_hdr_video_range(
        video_range,
        codec,
        stream_profile,
        video_range_type=video_range_type,
        dv_profile=dv_prof,
    ):
        if codec in {"dvhe", "dvh1"} or "profile 5" in stream_profile or dv_prof == 5:
            return True, "hdr_unsupported"
        if decode_profile == "software" or (decode_profile == "arm_safe" and pi_gen != 5):
            return True, "hdr_unsupported"

    if (
        decode_profile == "arm_safe"
        and pi_gen == 4
        and vp.get("pi_hevc_verified") is True
        and codec in {"hevc", "h265"}
        and _pi_hevc_direct_ok(
            width=video_width, height=height, bit_depth=bit_depth, fps=video_fps,
            bitrate=bitrate, stream_profile=stream_profile, video_range=video_range,
            video_range_type=video_range_type,
        )
    ):
        return False, "direct_ok"

    if decode_profile in {"software", "arm_safe"}:
        if decode_profile == "arm_safe" and pi_gen == 5:
            if codec in _SOFTWARE_HEAVY_CODECS and height > 1080:
                return True, "software_decode_high_cost"
        else:
            if codec in _SOFTWARE_HEAVY_CODECS and height >= 1080:
                return True, "software_decode_high_cost"
            if bit_depth > 8 and codec in _SOFTWARE_10BIT_HEAVY_CODECS:
                return True, "software_decode_10bit"
        if bitrate > 25_000_000:
            return True, "software_decode_high_bitrate"

    # Desktop GPU profiles: a completed decode probe overrides the codec
    # heuristics. Software decode stays fine up to 1080p; above that a codec the
    # GPU verifiably cannot decode is transcoded instead of burning the CPU.
    hw_key = hwdec_codec_key(codec, bit_depth, stream_profile)
    hw_ok = verified_hwdec_support(vp, hw_key)
    if not hw_key and codec in {"hevc", "h265"}:
        # 12-bit / range extensions: a passing Main or Main 10 probe proves
        # nothing, but a failing one still means software decode.
        base = verified_hwdec_support(vp, "hevc10" if bit_depth > 8 else "hevc")
        hw_ok = False if base is False else None
    if hw_ok is False and height > 1080:
        return True, "hwdec_unsupported_high_res"
    if hw_ok is True and hw_key == "hevc10":
        return False, "direct_ok"

    if codec in {"hevc", "h265"} and bit_depth > 8:
        hevc_10bit_ok = (
            decode_profile in {"intel_amd64_qsv", "intel_amd64_vaapi", "nvidia_cuda"}
            or bool(vp.get("vaapi_hevc_10bit")) is True
            or (decode_profile == "arm_safe" and pi_gen == 5 and height <= 1080)
        )
        if not hevc_10bit_ok:
            return True, "limited_hevc_10bit_support"
    return False, "direct_ok"
