# SPDX-License-Identifier: GPL-3.0-only
"""Bounded display-free mpv hardware decode probe and persistent result cache."""

from __future__ import annotations

import json
import os
import pathlib
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from typing import Any

SCHEMA_VERSION = 1
CODECS: tuple[str, ...] = ("h264", "hevc", "hevc10", "vp9", "av1")
PROBE_CLIPS_DIR = Path("/opt/relaytv-gpu-probes")
CACHE_FILENAME = "gpu_probe.json"

_CLIP_TIMEOUT_SEC = 4.0
_TOTAL_TIMEOUT_SEC = 15.0
_MAX_CLIP_BYTES = 4 * 1024 * 1024
_MAX_CACHE_BYTES = 64 * 1024

_KNOWN_BACKENDS: frozenset[str] = frozenset({"vaapi", "nvdec", "drm", ""})
_BACKEND_CONFIG: dict[str, tuple[str, frozenset[str]]] = {
    "vaapi": ("vaapi-copy", frozenset({"vaapi-copy", "vaapi"})),
    "nvdec": ("nvdec-copy", frozenset({"nvdec-copy", "nvdec"})),
}

_PLAY_PREFIX = "RELAYTV_GPU_PROBE_PLAY "
_STATUS_PREFIX = "RELAYTV_GPU_PROBE_STATUS "
_PLAY_MSG = (
    f"{_PLAY_PREFIX}"
    "hwdec=${hwdec-current} vo=${vo-configured} w=${video-out-params/w}"
)
_STATUS_MSG = (
    f"{_STATUS_PREFIX}"
    "hwdec=${hwdec-current} vo=${vo-configured} "
    "frame=${estimated-frame-number} tpos=${=time-pos}"
)
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_KV_RE = re.compile(r"([a-z]+)=(\S*)")
_SOFTWARE_FALLBACK_MARKERS: tuple[str, ...] = (
    "falling back to software decoding",
    "using software decoding",
    "error while decoding frame (hardware decoding)",
)


def _unavailable(backend: str) -> dict[str, Any]:
    return {
        "backend": backend if backend in _KNOWN_BACKENDS else "",
        "status": "unavailable",
        "codecs": {},
        "cached": False,
    }


def _normalize_render_node(backend: str, render_node: str) -> str | None:
    if backend != "vaapi":
        return ""
    raw = str(render_node or "").strip()
    if not raw:
        return ""
    if not raw.startswith("/") or any(ch in raw for ch in ("\x00", "\r", "\n")):
        return None
    return raw


def _status_for_codecs(codecs: dict[str, bool]) -> str:
    if all(codecs.values()):
        return "verified"
    if any(codecs.values()):
        return "partial"
    return "failed"


def _validate_cached_codecs(raw: Any) -> dict[str, bool] | None:
    if not isinstance(raw, dict) or set(raw.keys()) != set(CODECS):
        return None
    validated: dict[str, bool] = {}
    for codec in CODECS:
        val = raw.get(codec)
        if type(val) is not bool:
            return None
        validated[codec] = val
    # Never serve an all-false record from cache; re-probe so transient
    # device/driver failures cannot lock out hardware decode permanently.
    if not any(validated.values()):
        return None
    return validated


def read_cached(
    *,
    backend: str,
    render_node: str,
    fingerprint: str,
    cache_dir: pathlib.Path,
) -> dict[str, Any] | None:
    """Return a validated cached ``hardware_decode`` payload, or ``None``."""
    norm_backend = str(backend or "").strip().lower()
    if norm_backend not in _BACKEND_CONFIG:
        return None
    norm_node = _normalize_render_node(norm_backend, render_node)
    if norm_node is None:
        return None
    norm_fp = str(fingerprint or "").strip()
    if not norm_fp or cache_dir is None:
        return None

    try:
        path = Path(cache_dir) / CACHE_FILENAME
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > _MAX_CACHE_BYTES:
            return None
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None

    if not isinstance(obj, dict):
        return None
    if type(obj.get("schema_version")) is not int or obj.get("schema_version") != SCHEMA_VERSION:
        return None
    if obj.get("fingerprint") != norm_fp:
        return None
    if obj.get("backend") != norm_backend:
        return None
    if obj.get("render_node") != norm_node:
        return None

    codecs = _validate_cached_codecs(obj.get("codecs"))
    if codecs is None:
        return None

    return {
        "backend": norm_backend,
        "status": _status_for_codecs(codecs),
        "codecs": codecs,
        "cached": True,
    }


def _write_cache(
    *,
    cache_dir: Path,
    backend: str,
    render_node: str,
    fingerprint: str,
    codecs: dict[str, bool],
) -> None:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "fingerprint": fingerprint,
        "backend": backend,
        "render_node": render_node,
        "codecs": {codec: bool(codecs[codec]) for codec in CODECS},
    }
    tmp_path = ""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / CACHE_FILENAME
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{CACHE_FILENAME}.",
            suffix=".tmp",
            dir=cache_dir,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=True))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
        tmp_path = ""
    except OSError:
        pass
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _resolve_probe_clips(clips_dir: Path) -> dict[str, Path] | None:
    try:
        root = clips_dir.resolve(strict=True)
        if not root.is_dir():
            return None
    except OSError:
        return None

    clips: dict[str, Path] = {}
    for codec in CODECS:
        candidate = clips_dir / f"{codec}.mkv"
        try:
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(root):
                return None
            st = resolved.stat()
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > _MAX_CLIP_BYTES:
            return None
        clips[codec] = resolved
    return clips


def _build_probe_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    return env


def _build_mpv_cmd(
    *,
    hwdec_arg: str,
    clip_path: Path,
    vaapi_device: str = "",
) -> list[str]:
    cmd = [
        "mpv",
        "--no-config",
        "--vo=null",
        "--ao=null",
        "--no-audio",
        "--no-sub",
        "--no-osc",
        "--no-input-default-bindings",
        "--input-terminal=no",
        "--untimed",
        "--ytdl=no",
        f"--hwdec={hwdec_arg}",
        "--hwdec-codecs=all",
    ]
    if vaapi_device:
        cmd.append(f"--vaapi-device={vaapi_device}")
    cmd.extend(
        [
            f"--term-playing-msg={_PLAY_MSG}",
            f"--term-status-msg={_STATUS_MSG}",
            "--",
            str(clip_path),
        ]
    )
    return cmd


def _is_vaapi_device_unsupported(output: str) -> bool:
    low = output.lower()
    return "vaapi-device" in low and (
        "option not found" in low
        or "error parsing option" in low
        or "unknown option" in low
    )


def _parse_probe_records(output: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    cleaned = _ANSI_CSI_RE.sub("", output).replace("\r", "\n")
    play_records: list[dict[str, str]] = []
    status_records: list[dict[str, str]] = []
    for line in cleaned.splitlines():
        play_idx = line.find(_PLAY_PREFIX)
        if play_idx >= 0:
            tail = line[play_idx + len(_PLAY_PREFIX) :]
            play_records.append(dict(_KV_RE.findall(tail)))
            continue
        status_idx = line.find(_STATUS_PREFIX)
        if status_idx >= 0:
            tail = line[status_idx + len(_STATUS_PREFIX) :]
            status_records.append(dict(_KV_RE.findall(tail)))
    return play_records, status_records


def _evaluate_mpv_output(
    *,
    returncode: int,
    output: str,
    allowed_hwdecs: frozenset[str],
) -> tuple[bool, bool]:
    """Return ``(passed, transient)`` for a completed mpv clip run."""
    if returncode != 0:
        return False, True

    low_out = output.lower()
    if "end of file" not in low_out:
        return False, True

    play_records, status_records = _parse_probe_records(output)
    if not play_records or not status_records:
        return False, True

    for rec in play_records:
        if rec.get("vo") != "yes":
            return False, True
        try:
            if int(rec.get("w") or "0") <= 0:
                return False, True
        except ValueError:
            return False, True

    progressed = False
    for rec in status_records:
        if rec.get("vo") != "yes":
            return False, True
        try:
            if int(rec.get("frame") or "-1") >= 1:
                progressed = True
        except ValueError:
            pass
        try:
            if float(rec.get("tpos") or "0") > 0.0:
                progressed = True
        except ValueError:
            pass

    if not progressed:
        return False, True

    if any(marker in low_out for marker in _SOFTWARE_FALLBACK_MARKERS):
        return False, False

    for rec in (*play_records, *status_records):
        hwdec = (rec.get("hwdec") or "").strip().lower()
        if hwdec not in allowed_hwdecs:
            return False, False

    return True, False


def verify(
    *,
    backend: str,
    render_node: str,
    fingerprint: str,
    cache_dir: pathlib.Path,
) -> dict[str, Any]:
    """Verify per-codec hardware decode with display-free mpv and persistent cache."""
    norm_backend = str(backend or "").strip().lower()
    if norm_backend not in _BACKEND_CONFIG:
        return _unavailable(norm_backend)

    norm_node = _normalize_render_node(norm_backend, render_node)
    if norm_node is None:
        return _unavailable(norm_backend)

    norm_fp = str(fingerprint or "").strip()
    cache_root = Path(cache_dir) if cache_dir is not None else None

    if norm_fp and cache_root is not None:
        cached = read_cached(
            backend=norm_backend,
            render_node=norm_node,
            fingerprint=norm_fp,
            cache_dir=cache_root,
        )
        if cached is not None:
            return cached

    clips = _resolve_probe_clips(PROBE_CLIPS_DIR)
    if clips is None:
        return _unavailable(norm_backend)

    hwdec_arg, allowed_hwdecs = _BACKEND_CONFIG[norm_backend]
    env = _build_probe_env()
    use_vaapi_device = bool(norm_backend == "vaapi" and norm_node)
    deadline = time.monotonic() + _TOTAL_TIMEOUT_SEC

    codecs: dict[str, bool] = {}
    any_transient = False

    for codec in CODECS:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            codecs[codec] = False
            any_transient = True
            continue

        clip_path = clips[codec]
        vaapi_dev = norm_node if use_vaapi_device else ""
        cmd = _build_mpv_cmd(
            hwdec_arg=hwdec_arg,
            clip_path=clip_path,
            vaapi_device=vaapi_dev,
        )
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=min(_CLIP_TIMEOUT_SEC, remaining),
                check=False,
                env=env,
            )
        except FileNotFoundError:
            return _unavailable(norm_backend)
        except (OSError, subprocess.TimeoutExpired):
            codecs[codec] = False
            any_transient = True
            continue

        output = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        if vaapi_dev and proc.returncode != 0 and _is_vaapi_device_unsupported(output):
            use_vaapi_device = False
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                codecs[codec] = False
                any_transient = True
                continue
            retry_cmd = _build_mpv_cmd(
                hwdec_arg=hwdec_arg,
                clip_path=clip_path,
                vaapi_device="",
            )
            try:
                proc = subprocess.run(
                    retry_cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=min(_CLIP_TIMEOUT_SEC, remaining),
                    check=False,
                    env=env,
                )
            except FileNotFoundError:
                return _unavailable(norm_backend)
            except (OSError, subprocess.TimeoutExpired):
                codecs[codec] = False
                any_transient = True
                continue
            output = f"{proc.stdout or ''}\n{proc.stderr or ''}"

        passed, transient = _evaluate_mpv_output(
            returncode=proc.returncode,
            output=output,
            allowed_hwdecs=allowed_hwdecs,
        )
        codecs[codec] = passed
        if transient:
            any_transient = True

    status = _status_for_codecs(codecs)
    if (
        norm_fp
        and cache_root is not None
        and not any_transient
        and status in {"verified", "partial"}
    ):
        _write_cache(
            cache_dir=cache_root,
            backend=norm_backend,
            render_node=norm_node,
            fingerprint=norm_fp,
            codecs=codecs,
        )

    return {
        "backend": norm_backend,
        "status": status,
        "codecs": codecs,
        "cached": False,
    }
