# SPDX-License-Identifier: GPL-3.0-only
"""Unified Qt shell mpv engines, canonical snapshots, and control mailbox dispatcher.

Pure Python (no top-level PySide6 dependency) and environment-agnostic: all
configuration values are supplied explicitly by the caller.
"""

from __future__ import annotations

from collections import OrderedDict
import ctypes
import ctypes.util
from dataclasses import dataclass
import json
import math
import os
import platform
import socket
import subprocess
import tempfile
import time
import uuid
from typing import Any, Callable, Mapping

from .debug import get_logger
from .track_normalization import track_id
from .mpv_options import (
    LIBMPV_PROTECTED_OPTIONS,
    PROTECTED_STRUCTURAL_OPTIONS,  # noqa: F401
    SINGLETON_MPV_OPTIONS,  # noqa: F401
    compute_load_stream_property_updates,
    dedupe_mpv_args,
    filter_protected_extra_args,
    format_mpv_lang_list,  # noqa: F401
    has_opt,
    iter_libmpv_extra_options,
)

logger = get_logger("qt_shell_engine")

MPV_LOG_MAX_BYTES = 2_000_000
MPV_RENDER_UPDATE_FRAME = 1
DEFAULT_SAFE_HWDEC = "auto-safe"
# Private build with the upstream sync_file fd leak fix (f74adc4243bd).
# EGLFS must never silently load an affected distro library on the Pi.
DRM_QT_LIBMPV_PATH = "/opt/relaytv/libmpv-drm-qt/libmpv.so.2"

CANONICAL_SNAPSHOT_KEYS: tuple[str, ...] = (
    "mpv_runtime_initialized",
    "mpv_runtime_error",
    "mpv_runtime_paused",
    "mpv_runtime_time_pos",
    "mpv_runtime_duration",
    "mpv_runtime_volume",
    "mpv_runtime_mute",
    "mpv_runtime_core_idle",
    "mpv_runtime_eof_reached",
    "mpv_runtime_path",
    "mpv_runtime_current_vo",
    "mpv_runtime_current_ao",
    "mpv_runtime_hwdec_current",
    "mpv_runtime_aid",
    "mpv_runtime_sid",
    "mpv_runtime_sub_visibility",
    "mpv_runtime_seekable",
    "mpv_runtime_playlist_pos",
    "mpv_runtime_playlist_count",
    "mpv_runtime_track_list",
    "mpv_runtime_demuxer_cache_state",
    "mpv_runtime_playback_active",
    "mpv_runtime_stream_loaded",
    "mpv_runtime_playback_started",
    "mpv_runtime_sample_detail",
)

SUBPROCESS_SNAPSHOT_PROPS: tuple[str, ...] = (
    "pause",
    "time-pos",
    "duration",
    "volume",
    "mute",
    "core-idle",
    "eof-reached",
    "path",
    "current-vo",
    "current-ao",
    "hwdec-current",
    "aid",
    "sid",
    "sub-visibility",
    "seekable",
    "playlist-pos",
    "playlist-count",
    "demuxer-cache-state",
)

def _property_batch(names) -> bytes:
    return b"".join(
        json.dumps(
            {"command": ["get_property", name], "request_id": idx}, separators=(",", ":")
        ).encode() + b"\n"
        for idx, name in enumerate(names)
    )


_SNAPSHOT_WITH_TRACKS = (*SUBPROCESS_SNAPSHOT_PROPS, "track-list")
_SNAPSHOT_BATCHES = {
    names: _property_batch(names)
    for names in (SUBPROCESS_SNAPSHOT_PROPS, _SNAPSHOT_WITH_TRACKS)
}


# Sustained IPC silence (after the first reply) before a subprocess mpv is
# declared hung, and the longer window allowed before it has ever replied.
MPV_IPC_HANG_AFTER_SEC = 15.0
MPV_IPC_HANG_STARTUP_GRACE_SEC = 45.0
# The single liveness probe must itself be outstanding this long.
MPV_IPC_HANG_PROBE_MIN_WAIT_SEC = 5.0
# Blocking commands fail fast once IPC has been silent this long.
MPV_IPC_COMMAND_FAIL_FAST_SEC = 2.0
_HANG_PROBE_REQUEST_ID = 0x52545648
_HANG_PROBE_PAYLOAD = (
    json.dumps(
        {"command": ["get_property", "pid"], "request_id": _HANG_PROBE_REQUEST_ID},
        separators=(",", ":"),
    ).encode("utf-8")
    + b"\n"
)

STAGEABLE_MPV_PROPERTIES: frozenset[str] = frozenset(
    {
        "volume",
        "mute",
        "audio-device",
        "alang",
        "slang",
        "sid",
        "sub-auto",
        "user-agent",
        "referrer",
        "ytdl-format",
        "ytdl-raw-options",
        "log-file",
    }
)


def effective_mpv_hwdec(
    hwdec: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    if hwdec is not None:
        cleaned = str(hwdec).strip()
        if cleaned:
            return cleaned
    source_env = os.environ if env is None else env
    env_val = str(source_env.get("RELAYTV_MPV_HWDEC") or "").strip()
    return env_val or DEFAULT_SAFE_HWDEC


def optional_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        if value is None or value == "":
            return None
        return float(value)
    except Exception:
        return None


def optional_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        if value is None or value == "":
            return None
        return int(float(value))
    except Exception:
        return None


def optional_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def atomic_write_json(path: str, payload: dict[str, object]) -> None:
    if not path:
        return
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            dir=parent,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=True, separators=(",", ":"))
        os.replace(tmp, path)
        tmp = ""
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def ensure_private_log_file(path: str) -> None:
    target = str(path or "").strip()
    if not target:
        return
    try:
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except OSError:
        pass


def truncate_mpv_log(path: str, *, max_bytes: int = MPV_LOG_MAX_BYTES) -> bool:
    """Drop the mpv log once it gets large. Returns True when it was removed."""
    try:
        if os.path.exists(path) and os.path.getsize(path) > max_bytes:
            os.remove(path)
            return True
    except Exception:
        pass
    return False


def format_loadfile_opt(name: str, value: object) -> str:
    text = str(value or "")
    if any(ch in text for ch in (",", ";", '"', "'", "%", "\n", "\r", "\t", " ")):
        raw_len = len(text.encode("utf-8"))
        return f"{name}=%{raw_len}%{text}"
    return f"{name}={text}"


def build_mpv_args(
    stream: str,
    wid: int,
    *,
    audio: str | None = None,
    start_pos: float | None = None,
    ipc_path: str | None = None,
    audio_device: str | None = None,
    sub_lang: str | None = None,
    sub_off: bool = False,
    audio_lang: str | None = None,
    volume: float | None = None,
    mute: bool | None = None,
    ytdl_enabled: bool = True,
    ytdl_path: str | None = None,
    ytdl_format: str | None = None,
    ytdl_raw_options: str | None = None,
    user_agent: str | None = None,
    referrer: str | None = None,
    extra: list[str] | None = None,
    debug: bool = False,
    x11_bridge_mode: bool = False,
    arm_fast_profile: bool = False,
    machine: str | None = None,
    demuxer_max_back_bytes: str | None = None,
    rtsp_transport: str = "",
    hwdec: str | None = None,
    log_file: str = "/tmp/mpv.log",
    pause: bool | None = None,
) -> list[str]:
    extra_tokens = filter_protected_extra_args(extra)
    arch = (machine if machine is not None else (platform.machine() or "")).strip().lower()
    args = [
        "mpv",
        "--fs",
        f"--wid={wid}",
        "--no-terminal",
        "--force-window=yes",
        "--keep-open=no",
        # Survive `stop`/EOF instead of exiting, so the Qt shell (whose
        # heartbeat quits when mpv dies) stays up for the idle surface.
        "--idle=yes",
        "--osc=no",
        "--osd-level=0",
        "--osd-playing-msg=",
        "--term-playing-msg=",
    ]
    eff_log_file = str(log_file or "/tmp/mpv.log").strip() or "/tmp/mpv.log"
    truncate_mpv_log(eff_log_file)
    ensure_private_log_file(eff_log_file)
    # Qt owns pointer activity and the inactivity timer over the --wid child.
    if not has_opt(extra_tokens, "--input-cursor-passthrough"):
        args.append("--input-cursor-passthrough=yes")
    if not has_opt(extra_tokens, "--cursor-autohide"):
        args.append("--cursor-autohide=no")
    if not has_opt(args + extra_tokens, "--load-scripts"):
        args.append("--load-scripts=no")
    if not has_opt(args + extra_tokens, "--log-file"):
        args.append(f"--log-file={eff_log_file}")
    if debug and not has_opt(args + extra_tokens, "--msg-level"):
        args.append("--msg-level=all=debug")
    if (
        arm_fast_profile
        and arch in ("aarch64", "arm64")
        and not has_opt(args + extra_tokens, "--profile")
    ):
        args.append("--profile=fast")
    back_bytes = (str(demuxer_max_back_bytes or "").strip()) or (
        "128MiB" if arch in ("aarch64", "arm64") else "256MiB"
    )
    if not has_opt(args + extra_tokens, "--force-seekable"):
        args.append("--force-seekable=yes")
    if not has_opt(args + extra_tokens, "--demuxer-seekable-cache"):
        args.append("--demuxer-seekable-cache=yes")
    if not has_opt(args + extra_tokens, "--demuxer-max-back-bytes"):
        args.append(f"--demuxer-max-back-bytes={back_bytes}")
    rtsp_mode = str(rtsp_transport or "").strip()
    if rtsp_mode and not has_opt(args + extra_tokens, "--rtsp-transport"):
        args.append(f"--rtsp-transport={rtsp_mode}")
    eff_hwdec = effective_mpv_hwdec(hwdec)
    if eff_hwdec and not has_opt(args + extra_tokens, "--hwdec"):
        args.append(f"--hwdec={eff_hwdec}")
    if ipc_path:
        args.append(f"--input-ipc-server={ipc_path}")

    # File-scoped options are wrapped in a --{ ... --} group around the stream
    # URL so they do not stick across subsequent `loadfile ... replace` calls.
    file_opts: list[str] = []
    if audio:
        file_opts.append(f"--audio-file={audio}")
    if user_agent:
        args.append(f"--user-agent={user_agent}")
    if referrer:
        args.append(f"--referrer={referrer}")
    pos = optional_float(start_pos)
    if pos is not None and pos > 0.0:
        start_value = f"{pos:.3f}".rstrip("0").rstrip(".")
        file_opts.append(f"--start={start_value}")
    if ytdl_enabled and str(stream or "").strip().lower().startswith(("rtsp://", "rtsps://")):
        file_opts.append("--ytdl=no")
    if audio_device:
        args.append(f"--audio-device={audio_device}")
    if sub_off:
        args.append("--sub-auto=no")
        args.append("--sid=no")
    elif sub_lang:
        args.append("--sub-auto=fuzzy")
        args.append(f"--slang={sub_lang}")
    if audio_lang:
        args.append(f"--alang={audio_lang}")
    if volume is not None:
        args.append(f"--volume={float(volume):g}")
    if mute is not None:
        args.append(f"--mute={'yes' if mute else 'no'}")
    if pause is True:
        args.append("--pause=yes")
    if ytdl_enabled:
        args.append("--ytdl=yes")
        ypath = (ytdl_path or "").strip() or "yt-dlp"
        args.append(f"--script-opts=ytdl_hook-ytdl_path={ypath}")
        yfmt = (ytdl_format or "").strip()
        if yfmt:
            args.append(f"--ytdl-format={yfmt}")
        yraw = (ytdl_raw_options or "").strip()
        if yraw:
            args.append(f"--ytdl-raw-options={yraw}")
    else:
        args.append("--ytdl=no")
    if x11_bridge_mode:
        if not has_opt(args + extra_tokens, "--vo"):
            args.append("--vo=gpu")
        if not has_opt(args + extra_tokens, "--gpu-context"):
            args.append("--gpu-context=x11egl")

    args = dedupe_mpv_args(args, extra_tokens)
    if file_opts:
        if str(stream).startswith("-"):
            args.extend(["--{", *file_opts, "--", stream, "--}"])
        else:
            args.extend(["--{", *file_opts, stream, "--}"])
    else:
        args.extend(["--", stream])
    return args


def _subtitle_id(raw: object) -> int | str | bool | None:
    if raw is False or raw == "no":
        return raw
    if str(raw).lower() in {"false", "0", "-1"}:
        return False
    return track_id(raw)


def normalize_track_list(raw: object) -> list[dict[str, object]] | None:
    if not isinstance(raw, list):
        return None
    out: list[dict[str, object]] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        item: dict[str, object] = {}
        kind = str(row.get("type") or "").strip().lower()
        if kind:
            item["type"] = kind
        tid = track_id(row.get("id"))
        if tid is not None:
            item["id"] = tid
        for key in ("src-id", "ff-index"):
            try:
                item[key] = int(row.get(key))
            except Exception:
                pass
        external_name = str(row.get("external-filename") or "").replace("\\", "/").rsplit("/", 1)[-1]
        for key in ("lang", "language", "title", "name", "codec"):
            val = str(row.get(key) or "").strip()
            if key in ("title", "name") and val == external_name:
                continue
            if val:
                item[key] = val
        if "selected" in row:
            item["selected"] = bool(row.get("selected"))
        if kind == "video" and row.get("albumart"):
            item["albumart"] = True
        for key in ("default", "forced", "external"):
            if key in row:
                item[key] = bool(row[key])
        if item:
            out.append(item)
    return out


class TrackListCache:
    """Shared per-item and per-selection track-list cache for both mpv engines."""

    def __init__(self, *, refresh_sec: float = 5.0) -> None:
        self.tracks: list[dict[str, object]] | None = None
        self.ts: float = 0.0
        self.selection: tuple | None = None
        self.path: str = ""
        self.refresh_sec: float = max(1.0, float(refresh_sec or 5.0))

    def clear(self) -> None:
        self.tracks = None
        self.ts = 0.0
        self.selection = None
        self.path = ""

    def invalidate(self) -> None:
        self.clear()

    def get_or_refresh(
        self,
        *,
        aid: int | None,
        sid: object = None,
        playlist_pos: int | None = None,
        path: str,
        fetch_fn: Callable[[], object],
        refresh_sec: float | None = None,
        now: float | None = None,
    ) -> list[dict[str, object]] | None:
        path_norm = str(path or "").strip()
        if not path_norm:
            self.clear()
            return None
        current = time.monotonic() if now is None else float(now)
        eff_refresh = max(
            1.0, float(self.refresh_sec if refresh_sec is None else refresh_sec)
        )
        # mpv can report an empty list before the first frame. Recheck on
        # the next sample so short videos also get a display inhibitor.
        selection = (aid, sid, playlist_pos)
        if path_norm != self.path or selection != self.selection:
            self.clear()
        if not self.tracks or self.ts <= 0 or current - self.ts >= eff_refresh:
            normalized = normalize_track_list(fetch_fn())
            if normalized is not None:
                self.tracks = normalized
                self.ts = current
                self.selection = selection
                self.path = path_norm
        return self.tracks


def extract_dvr_status(
    cache_state: dict[str, Any] | None,
    *,
    pos: float | None = None,
    dur: float | None = None,
    is_live: bool = False,
) -> dict[str, Any] | None:
    """Expose only the newest contiguous range usable for cached seeking.

    Duration and cache-end can extend beyond decodable cached packets. Neither
    is a safe seek boundary, even when mpv reports no seekable ranges at all.
    """
    if not is_live:
        return None
    cache = cache_state if isinstance(cache_state, dict) else {}
    ranges: list[tuple[float, float]] = []
    raw_ranges = cache.get("seekable-ranges")
    for entry in raw_ranges if isinstance(raw_ranges, list) else []:
        if not isinstance(entry, dict):
            continue
        try:
            start, end = float(entry["start"]), float(entry["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(start) and math.isfinite(end) and end > max(0.0, start):
            ranges.append((max(0.0, start), end))

    # mpv returns ranges in arbitrary order, sometimes with overlapping ranges.
    # Join overlaps, but never bridge a gap the demuxer cannot seek within.
    merged: list[tuple[float, float]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    buffer_start, live_edge = merged[-1] if merged else (None, None)
    window_sec = live_edge - buffer_start if merged else 0.0
    try:
        position = float(pos)
    except (TypeError, ValueError):
        position = math.nan
    delay_sec = max(0.0, live_edge - position) if merged and math.isfinite(position) else 0.0

    return {
        "supported": True,
        "seekable": window_sec >= 2.0,
        # Keep the actual boundaries: rounding outward can advertise uncached data.
        "buffer_start": buffer_start,
        "buffer_end": live_edge,
        "live_edge": live_edge,
        "window_sec": round(window_sec, 2),
        "delay_sec": round(delay_sec, 2),
        "is_at_live": delay_sec < 5.0,
    }


def build_runtime_snapshot(
    *,
    initialized: bool,
    error: str = "",
    paused: bool | None = None,
    time_pos: float | None = None,
    duration: float | None = None,
    volume: float | None = None,
    mute: bool | None = None,
    core_idle: bool | None = None,
    eof_reached: bool | None = None,
    path: str = "",
    current_vo: str = "",
    current_ao: str = "",
    hwdec_current: str = "",
    aid: int | None = None,
    sid: int | str | bool | None = None,
    sub_visibility: bool | None = None,
    seekable: bool | None = None,
    playlist_pos: int | None = None,
    playlist_count: int | None = None,
    track_list: list[dict[str, object]] | None = None,
    demuxer_cache_state: object = None,
    sample_detail: str = "",
) -> dict[str, object]:
    """Build the canonical ``mpv_runtime_*`` telemetry dictionary shared by all engines."""
    path_norm = str(path or "").strip()
    playback_active = bool(path_norm) and (core_idle is not True) and (eof_reached is not True)
    # A valid playback clock survives core-idle during seeks and cache stalls.
    playback_started = bool(
        path_norm and eof_reached is not True
        and isinstance(time_pos, (int, float))
        and not isinstance(time_pos, bool)
        and float(time_pos) >= 0.0
    )
    cache_state = demuxer_cache_state if isinstance(demuxer_cache_state, dict) else None
    return {
        "mpv_runtime_initialized": bool(initialized),
        "mpv_runtime_error": str(error or ""),
        "mpv_runtime_paused": paused,
        "mpv_runtime_time_pos": time_pos,
        "mpv_runtime_duration": duration,
        "mpv_runtime_volume": volume,
        "mpv_runtime_mute": mute,
        "mpv_runtime_core_idle": core_idle,
        "mpv_runtime_eof_reached": eof_reached,
        "mpv_runtime_path": path_norm,
        "mpv_runtime_current_vo": str(current_vo or "").strip(),
        "mpv_runtime_current_ao": str(current_ao or "").strip(),
        "mpv_runtime_hwdec_current": str(hwdec_current or "").strip(),
        "mpv_runtime_aid": aid,
        "mpv_runtime_sid": sid,
        "mpv_runtime_sub_visibility": sub_visibility,
        "mpv_runtime_seekable": seekable,
        "mpv_runtime_playlist_pos": playlist_pos,
        "mpv_runtime_playlist_count": playlist_count,
        "mpv_runtime_track_list": track_list,
        "mpv_runtime_demuxer_cache_state": cache_state,
        "mpv_runtime_playback_active": playback_active,
        "mpv_runtime_stream_loaded": bool(path_norm),
        "mpv_runtime_playback_started": playback_started,
        "mpv_runtime_sample_detail": str(sample_detail or ""),
    }


@dataclass
class StagedMpvOptions:
    """Mutable mpv options staged while the ARM subprocess player is idle."""

    volume: float | None = None
    mute: bool | None = None
    audio_device: str | None = None
    audio_lang: str | None = None
    sub_lang: str | None = None
    sub_off: bool = False
    user_agent: str | None = None
    referrer: str | None = None
    ytdl_enabled: bool = True
    ytdl_path: str | None = None
    ytdl_format: str | None = None
    ytdl_raw_options: str | None = None
    log_file: str | None = None
    pi_hls_height: int | None = None

    def apply_property(self, name: str, value: object) -> bool:
        key = str(name or "").strip().lower()
        if key not in STAGEABLE_MPV_PROPERTIES:
            return False
        if key == "volume":
            val = optional_float(value)
            if val is not None:
                self.volume = val
        elif key == "mute":
            bval = optional_bool(value)
            if bval is not None:
                self.mute = bval
        elif key == "audio-device":
            cleaned = str(value or "").strip()
            self.audio_device = None if (not cleaned or cleaned.lower() == "auto") else cleaned
        elif key == "alang":
            self.audio_lang = str(value or "").strip() or None
        elif key == "slang":
            self.sub_lang = str(value or "").strip() or None
        elif key == "sid":
            text = str(value or "").strip().lower()
            self.sub_off = (value is False) or (text in ("no", "0", "false"))
        elif key == "sub-auto":
            text = str(value or "").strip().lower()
            if text == "no":
                self.sub_off = True
            # Only a successful sid change can undo an explicit sid=no.
        elif key == "user-agent":
            self.user_agent = str(value or "").strip() or None
        elif key == "referrer":
            self.referrer = str(value or "").strip() or None
        elif key == "ytdl-format":
            self.ytdl_format = str(value or "").strip() or None
        elif key == "ytdl-raw-options":
            self.ytdl_raw_options = str(value or "").strip() or None
        elif key == "log-file":
            self.log_file = str(value or "").strip() or None
        return True

    def merge_load_options(self, options: dict[str, object] | None) -> None:
        if not isinstance(options, dict) or not options:
            return
        if isinstance(height := options.get("pi_hls_height"), int) and height > 0:
            self.pi_hls_height = height
        if "user_agent" in options and options["user_agent"] is not None:
            self.user_agent = str(options["user_agent"]).strip() or None
        if "referrer" in options and options["referrer"] is not None:
            self.referrer = str(options["referrer"]).strip() or None
        if "ytdl_format" in options and options["ytdl_format"] is not None:
            self.ytdl_format = str(options["ytdl_format"]).strip() or None
        if "ytdl_raw_options" in options and options["ytdl_raw_options"] is not None:
            self.ytdl_raw_options = str(options["ytdl_raw_options"]).strip() or None
        if "audio_lang" in options and options["audio_lang"] is not None:
            self.audio_lang = str(options["audio_lang"]).strip() or None
        if "audio_device" in options and options["audio_device"] is not None:
            cleaned = str(options["audio_device"]).strip()
            self.audio_device = None if (not cleaned or cleaned.lower() == "auto") else cleaned
        if "volume" in options and options["volume"] is not None:
            val = optional_float(options["volume"])
            if val is not None:
                self.volume = val
        if "mute" in options and options["mute"] is not None:
            bval = optional_bool(options["mute"])
            if bval is not None:
                self.mute = bval

        has_sub_off = "sub_off" in options and options["sub_off"] is not None
        has_sub_lang = "sub_lang" in options and options["sub_lang"] is not None
        sub_lang_str = str(options.get("sub_lang") or "").strip() if has_sub_lang else ""
        if has_sub_off and bool(options["sub_off"]):
            self.sub_off = True
            self.sub_lang = None
        elif has_sub_off and (not bool(options["sub_off"])):
            self.sub_off = False
            if has_sub_lang:
                self.sub_lang = sub_lang_str or None
        elif has_sub_lang:
            self.sub_lang = sub_lang_str or None
            if sub_lang_str:
                self.sub_off = False


class _MpvOpenGLInitParams(ctypes.Structure):
    _fields_ = [
        ("get_proc_address", ctypes.c_void_p),
        ("get_proc_address_ctx", ctypes.c_void_p),
        ("extra_exts", ctypes.c_void_p),
    ]


class _MpvOpenGLFBO(ctypes.Structure):
    _fields_ = [
        ("fbo", ctypes.c_int),
        ("w", ctypes.c_int),
        ("h", ctypes.c_int),
        ("internal_format", ctypes.c_int),
    ]


class _MpvRenderParam(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("data", ctypes.c_void_p),
    ]


class _MpvNodeList(ctypes.Structure):
    pass


class _MpvNodeUnion(ctypes.Union):
    _fields_ = [
        ("string", ctypes.c_char_p),
        ("flag", ctypes.c_int),
        ("int64", ctypes.c_int64),
        ("double_", ctypes.c_double),
        ("list", ctypes.POINTER(_MpvNodeList)),
        ("ba", ctypes.c_void_p),
    ]


class _MpvNode(ctypes.Structure):
    _fields_ = [
        ("u", _MpvNodeUnion),
        ("format", ctypes.c_int),
    ]


_MpvNodeList._fields_ = [
    ("num", ctypes.c_int),
    ("values", ctypes.POINTER(_MpvNode)),
    ("keys", ctypes.POINTER(ctypes.c_char_p)),
]

_MPV_RENDER_PARAM_INVALID = 0
_MPV_RENDER_PARAM_API_TYPE = 1
_MPV_RENDER_PARAM_OPENGL_INIT_PARAMS = 2
_MPV_RENDER_PARAM_OPENGL_FBO = 3
_MPV_RENDER_PARAM_FLIP_Y = 4

_MPV_FORMAT_STRING = 1
_MPV_FORMAT_OSD_STRING = 2
_MPV_FORMAT_FLAG = 3
_MPV_FORMAT_INT64 = 4
_MPV_FORMAT_DOUBLE = 5
_MPV_FORMAT_NODE = 6
_MPV_FORMAT_NODE_ARRAY = 7
_MPV_FORMAT_NODE_MAP = 8


def _find_libmpv() -> str | None:
    p = ctypes.util.find_library("mpv")
    if p:
        return p
    for cand in ("libmpv.so.2", "libmpv.so"):
        try:
            ctypes.CDLL(cand)
            return cand
        except Exception:
            continue
    return None


def _as_c_str(value: str) -> bytes:
    return value.encode("utf-8", errors="ignore")


class LibMpvEngine:
    """In-process libmpv OpenGL render engine with canonical runtime snapshots."""

    def __init__(
        self,
        *,
        debug: bool = False,
        log_file: str = "/tmp/mpv.log",
        extra_args: list[str] | None = None,
        demuxer_max_back_bytes: str | None = None,
        rtsp_transport: str = "",
        hwdec: str | None = None,
        arm_fast_profile: bool = False,
        require_render_context: bool = False,
        track_list_refresh_sec: float = 5.0,
        on_rotate_log: Callable[[Callable[[str], None]], None] | None = None,
    ) -> None:
        self.debug = bool(debug)
        self._default_log_file = str(log_file or "/tmp/mpv.log").strip() or "/tmp/mpv.log"
        self._default_extra_args = list(extra_args or [])
        self._default_demuxer_max_back_bytes = (
            str(demuxer_max_back_bytes).strip() if demuxer_max_back_bytes else None
        )
        self._default_rtsp_transport = str(rtsp_transport or "").strip()
        self._default_hwdec = str(hwdec).strip() if hwdec is not None and str(hwdec).strip() else None
        self._default_arm_fast_profile = bool(arm_fast_profile)
        self._track_list_refresh_sec = max(1.0, float(track_list_refresh_sec or 5.0))
        self._on_rotate_log = on_rotate_log
        self._lib: Any = None
        self._handle = ctypes.c_void_p()
        self._render_ctx = ctypes.c_void_p()
        self._api_type = ctypes.c_char_p(b"opengl")
        self._flip_y = ctypes.c_int(1)
        self._gl_init_params: _MpvOpenGLInitParams | None = None
        self._gl_proc_cb: Any = None
        self._update_cb: Any = None
        self._has_update_callback = False
        self._have_render = False
        self.require_render_context = require_render_context
        self.rendered_frames = 0
        self._sub_forced_off = False
        self._track_list_cache = TrackListCache(refresh_sec=self._track_list_refresh_sec)

    def _bind_api(self) -> None:
        if self._lib is not None:
            return
        lib_path = DRM_QT_LIBMPV_PATH if self.require_render_context else _find_libmpv()
        if not lib_path:
            raise RuntimeError("libmpv shared library not found")
        self._lib = ctypes.CDLL(lib_path)

        self._lib.mpv_create.restype = ctypes.c_void_p
        self._lib.mpv_set_option_string.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        self._lib.mpv_set_option_string.restype = ctypes.c_int
        self._lib.mpv_initialize.argtypes = [ctypes.c_void_p]
        self._lib.mpv_initialize.restype = ctypes.c_int
        self._lib.mpv_command.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p)]
        self._lib.mpv_command.restype = ctypes.c_int
        if hasattr(self._lib, "mpv_get_property_string"):
            self._lib.mpv_get_property_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            self._lib.mpv_get_property_string.restype = ctypes.c_void_p
        if hasattr(self._lib, "mpv_set_property_string"):
            self._lib.mpv_set_property_string.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_char_p,
            ]
            self._lib.mpv_set_property_string.restype = ctypes.c_int
        if hasattr(self._lib, "mpv_get_property"):
            self._lib.mpv_get_property.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_void_p,
            ]
            self._lib.mpv_get_property.restype = ctypes.c_int
        if hasattr(self._lib, "mpv_free"):
            self._lib.mpv_free.argtypes = [ctypes.c_void_p]
            self._lib.mpv_free.restype = None
        if hasattr(self._lib, "mpv_free_node_contents"):
            self._lib.mpv_free_node_contents.argtypes = [ctypes.POINTER(_MpvNode)]
            self._lib.mpv_free_node_contents.restype = None
        self._lib.mpv_error_string.argtypes = [ctypes.c_int]
        self._lib.mpv_error_string.restype = ctypes.c_char_p
        self._lib.mpv_terminate_destroy.argtypes = [ctypes.c_void_p]
        self._lib.mpv_terminate_destroy.restype = None
        self._lib.mpv_render_context_create.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.POINTER(_MpvRenderParam),
        ]
        self._lib.mpv_render_context_create.restype = ctypes.c_int
        self._lib.mpv_render_context_free.argtypes = [ctypes.c_void_p]
        self._lib.mpv_render_context_free.restype = None
        self._lib.mpv_render_context_render.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_MpvRenderParam),
        ]
        self._lib.mpv_render_context_render.restype = ctypes.c_int
        if hasattr(self._lib, "mpv_render_context_update"):
            self._lib.mpv_render_context_update.argtypes = [ctypes.c_void_p]
            self._lib.mpv_render_context_update.restype = ctypes.c_uint64
        if hasattr(self._lib, "mpv_render_context_set_update_callback"):
            self._lib.mpv_render_context_set_update_callback.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            self._lib.mpv_render_context_set_update_callback.restype = None

    def _err(self, code: int) -> str:
        if self._lib is None:
            return f"mpv_error={code}"
        try:
            raw = self._lib.mpv_error_string(int(code))
            if raw:
                return raw.decode("utf-8", errors="ignore")
        except Exception:
            pass
        return f"mpv_error={code}"

    def _set_opt(self, name: str, value: str) -> None:
        if self._lib is None or not self._handle:
            raise RuntimeError("mpv handle unavailable")
        rc = int(self._lib.mpv_set_option_string(self._handle, _as_c_str(name), _as_c_str(value)))
        if rc < 0:
            raise RuntimeError(f"set_option {name}={value} failed: {self._err(rc)}")

    def _set_opt_best_effort(self, name: str, value: str) -> None:
        try:
            self._set_opt(name, value)
        except Exception as exc:
            if self.debug:
                logger.info("libmpv option skipped: %s=%s (%s)", name, value, exc)

    def _command(self, *parts: str) -> None:
        if self._lib is None or not self._handle:
            raise RuntimeError("mpv handle unavailable")
        arr = (ctypes.c_char_p * (len(parts) + 1))()
        for idx, part in enumerate(parts):
            arr[idx] = _as_c_str(str(part))
        arr[len(parts)] = None
        rc = int(self._lib.mpv_command(self._handle, arr))
        if rc < 0:
            raise RuntimeError(f"mpv command failed ({' '.join(parts)}): {self._err(rc)}")

    @staticmethod
    def _command_arg(value: object) -> str:
        if isinstance(value, bool):
            return "yes" if value else "no"
        if value is None:
            return ""
        return str(value)

    def command_list(self, parts: list[object]) -> None:
        items = [self._command_arg(part) for part in list(parts or [])]
        if not items:
            raise RuntimeError("command list empty")
        if items[0] == "set_property" and len(parts) >= 3:
            self.set_property(items[1], parts[2])
            return
        if items[0] in {"loadfile", "playlist-next", "playlist-prev", "stop"}:
            self._track_list_cache.clear()
        self._command(*items)

    def load_stream(
        self,
        stream: str,
        audio: str | None = None,
        start_pos: float | None = None,
        *,
        options: dict[str, object] | None = None,
        pause: bool | None = False,
    ) -> None:
        s = str(stream or "").strip()
        if not s:
            raise RuntimeError("stream required")
        if self.require_render_context and not self.render_context_ready():
            raise RuntimeError("libmpv render context not ready")

        if isinstance(options, dict) and options:
            updates, next_sub_off = compute_load_stream_property_updates(
                options,
                sub_forced_off=bool(getattr(self, "_sub_forced_off", False)),
            )
            for prop_name, prop_val in updates:
                self.set_property(prop_name, prop_val)
            self._sub_forced_off = next_sub_off

        self._track_list_cache.clear()

        a = str(audio or "").strip() if isinstance(audio, str) else ""
        pos = optional_float(start_pos)
        load_opts: list[str] = []
        if pos is not None and pos > 0.0:
            load_opts.append(f"start={f'{pos:.3f}'.rstrip('0').rstrip('.')}")
        if a:
            load_opts.append(format_loadfile_opt("audio-files-append", a))
        if s.lower().startswith(("rtsp://", "rtsps://")):
            load_opts.append("ytdl=no")
        if pause is True:
            self.set_property("pause", True)
        if load_opts:
            self._command("loadfile", s, "replace", "-1", ",".join(load_opts))
        else:
            self._command("loadfile", s, "replace")
        if pause is False:
            self.set_property("pause", False)

    def set_property(self, name: str, value: object) -> None:
        key = str(name or "").strip()
        if not key:
            raise RuntimeError("property name required")
        key_lower = key.lower()
        if key_lower in ("aid", "sid", "sub-auto", "sub-visibility"):
            self._track_list_cache.clear()

        setter = (
            getattr(self._lib, "mpv_set_property_string", None) if self._lib is not None else None
        )
        arg = self._command_arg(value)
        if setter is not None and self._handle:
            rc = int(setter(self._handle, _as_c_str(key), _as_c_str(arg)))
            if rc < 0:
                raise RuntimeError(f"set_property {key}={arg} failed: {self._err(rc)}")
        else:
            self._command("set", key, arg)
        # Track the applied selection, not an attempted write. Restoring
        # sub-auto alone leaves sid=no until the following sid write succeeds.
        if key_lower == "sid":
            text = str(value or "").strip().lower()
            self._sub_forced_off = (value is False) or (text in ("no", "0", "false"))
        elif key_lower == "sub-auto" and str(value).strip().lower() == "no":
            self._sub_forced_off = True

    def _get_property_string(self, name: str) -> str | None:
        if self._lib is None or not self._handle:
            raise RuntimeError("mpv handle unavailable")
        getter = getattr(self._lib, "mpv_get_property_string", None)
        freer = getattr(self._lib, "mpv_free", None)
        if getter is None or freer is None:
            raise RuntimeError("mpv_get_property_string unavailable")
        raw_ptr = ctypes.c_void_p(getter(self._handle, _as_c_str(name)))
        if not raw_ptr.value:
            return None
        try:
            raw = ctypes.cast(raw_ptr, ctypes.c_char_p).value
            if raw is None:
                return None
            return raw.decode("utf-8", errors="replace")
        finally:
            freer(raw_ptr)

    @staticmethod
    def _node_to_python(node: _MpvNode):
        fmt = int(getattr(node, "format", 0) or 0)
        if fmt in (_MPV_FORMAT_STRING, _MPV_FORMAT_OSD_STRING):
            raw = node.u.string
            if not raw:
                return ""
            try:
                return raw.decode("utf-8", errors="replace")
            except Exception:
                return ""
        if fmt == _MPV_FORMAT_FLAG:
            return bool(node.u.flag)
        if fmt == _MPV_FORMAT_INT64:
            return int(node.u.int64)
        if fmt == _MPV_FORMAT_DOUBLE:
            return float(node.u.double_)
        if fmt in (_MPV_FORMAT_NODE_ARRAY, _MPV_FORMAT_NODE_MAP):
            node_list_ptr = node.u.list
            if not node_list_ptr:
                return [] if fmt == _MPV_FORMAT_NODE_ARRAY else {}
            node_list = node_list_ptr.contents
            count = max(0, int(node_list.num or 0))
            if fmt == _MPV_FORMAT_NODE_ARRAY:
                return [
                    LibMpvEngine._node_to_python(node_list.values[idx]) for idx in range(count)
                ]
            out: dict[str, object] = {}
            for idx in range(count):
                key = ""
                try:
                    key_ptr = node_list.keys[idx] if node_list.keys else None
                    if key_ptr:
                        key = key_ptr.decode("utf-8", errors="replace")
                except Exception:
                    key = ""
                if not key:
                    key = str(idx)
                out[key] = LibMpvEngine._node_to_python(node_list.values[idx])
            return out
        return None

    def _get_property_node(self, name: str):
        if self._lib is None or not self._handle:
            raise RuntimeError("mpv handle unavailable")
        getter = getattr(self._lib, "mpv_get_property", None)
        freer = getattr(self._lib, "mpv_free_node_contents", None)
        if getter is None or freer is None:
            raise RuntimeError("mpv_get_property unavailable")
        node = _MpvNode()
        rc = int(getter(self._handle, _as_c_str(name), _MPV_FORMAT_NODE, ctypes.byref(node)))
        if rc < 0:
            raise RuntimeError(f"get_property {name} failed: {self._err(rc)}")
        try:
            return self._node_to_python(node)
        finally:
            freer(ctypes.byref(node))

    @staticmethod
    def _normalize_track_list(raw):
        return normalize_track_list(raw)

    def _runtime_track_list(
        self,
        *,
        aid: int | None,
        sid: object = None,
        playlist_pos: int | None = None,
        path: str,
        read_node,
        refresh_sec: float | None = None,
    ) -> list[dict[str, object]] | None:
        return self._track_list_cache.get_or_refresh(
            aid=aid, sid=sid, playlist_pos=playlist_pos, path=path,
            refresh_sec=refresh_sec, fetch_fn=lambda: read_node("track-list"),
        )

    def runtime_snapshot(self) -> dict[str, object]:
        rotate_fn = getattr(self, "_on_rotate_log", None)
        if callable(rotate_fn):
            rotate_fn(lambda p: (ensure_private_log_file(p), self.set_property("log-file", p)))
        prop_errors: list[str] = []

        def _read(name: str) -> str | None:
            try:
                return self._get_property_string(name)
            except Exception as exc:
                prop_errors.append(f"{name}:{type(exc).__name__}")
                return None

        def _read_node(name: str):
            try:
                return self._get_property_node(name)
            except Exception as exc:
                prop_errors.append(f"{name}:{type(exc).__name__}")
                return None

        paused = optional_bool(_read("pause"))
        time_pos = optional_float(_read("time-pos"))
        duration = optional_float(_read("duration"))
        volume = optional_float(_read("volume"))
        mute = optional_bool(_read("mute"))
        core_idle = optional_bool(_read("core-idle"))
        eof_reached = optional_bool(_read("eof-reached"))
        path = str(_read("path") or "").strip()
        current_vo = str(_read("current-vo") or "").strip()
        current_ao = str(_read("current-ao") or "").strip()
        hwdec_current = str(_read("hwdec-current") or "").strip()
        aid = track_id(_read("aid"))
        sid = _subtitle_id(_read("sid"))
        playlist_pos = optional_int(_read("playlist-pos"))
        playlist_count = optional_int(_read("playlist-count"))
        track_list = self._runtime_track_list(
            aid=aid, sid=sid, playlist_pos=playlist_pos, path=path, read_node=_read_node
        )
        demuxer_cache_state = None
        try:
            demuxer_cache_state = self._get_property_node("demuxer-cache-state")
        except Exception:
            pass

        err = ",".join(prop_errors[:4]) if (prop_errors and not path) else ""
        return build_runtime_snapshot(
            initialized=True,
            error=err,
            paused=paused,
            time_pos=time_pos,
            duration=duration,
            volume=volume,
            mute=mute,
            core_idle=core_idle,
            eof_reached=eof_reached,
            path=path,
            current_vo=current_vo,
            current_ao=current_ao,
            hwdec_current=hwdec_current,
            aid=aid,
            sid=sid,
            sub_visibility=optional_bool(_read("sub-visibility")),
            seekable=optional_bool(_read("seekable")),
            playlist_pos=playlist_pos,
            playlist_count=playlist_count,
            track_list=track_list,
            demuxer_cache_state=demuxer_cache_state,
            sample_detail=("property_read_degraded" if prop_errors else ""),
        )

    def start(
        self,
        *,
        stream: str,
        audio: str | None,
        start_pos: float | None,
        ipc_path: str | None,
        audio_device: str | None,
        sub_lang: str | None,
        audio_lang: str | None = None,
        sub_off: bool = False,
        volume: float | None,
        ytdl_enabled: bool,
        ytdl_path: str | None,
        ytdl_format: str | None,
        ytdl_raw_options: str | None,
        user_agent: str | None,
        referrer: str | None,
        log_file: str | None = None,
        extra_args: list[str] | None = None,
        demuxer_max_back_bytes: str | None = None,
        rtsp_transport: str | None = None,
        hwdec: str | None = None,
        arm_fast_profile: bool | None = None,
        machine: str | None = None,
    ) -> None:
        self._bind_api()
        handle = ctypes.c_void_p(self._lib.mpv_create())
        if not handle:
            raise RuntimeError("mpv_create returned null handle")
        self._handle = handle

        try:
            arch = (machine if machine is not None else (platform.machine() or "")).strip().lower()
            eff_back_bytes = (
                str(
                    demuxer_max_back_bytes
                    if demuxer_max_back_bytes is not None
                    else (self._default_demuxer_max_back_bytes or "")
                ).strip()
                or ("128MiB" if arch in ("aarch64", "arm64") else "256MiB")
            )
            eff_rtsp = str(
                rtsp_transport if rtsp_transport is not None else self._default_rtsp_transport
            ).strip()
            eff_log_file = (
                str(log_file if log_file is not None else self._default_log_file).strip()
                or "/tmp/mpv.log"
            )
            eff_arm_fast = (
                bool(arm_fast_profile)
                if arm_fast_profile is not None
                else bool(self._default_arm_fast_profile)
            )
            eff_extra = list(self._default_extra_args if extra_args is None else extra_args)
            accepted_extra, dropped_extra = iter_libmpv_extra_options(
                eff_extra,
                protected=LIBMPV_PROTECTED_OPTIONS,
            )
            accepted_flags = [f"--{name}" for name, _value in accepted_extra]
            eff_hwdec = effective_mpv_hwdec(
                hwdec if hwdec is not None else getattr(self, "_default_hwdec", None)
            )

            # Ensure libmpv renders into our Qt OpenGL context, not a native window.
            if not self.require_render_context:
                self._set_opt("vo", "libmpv")
            self._set_opt_best_effort("gpu-api", "opengl")
            if eff_hwdec and not has_opt(accepted_flags, "--hwdec"):
                self._set_opt_best_effort("hwdec", eff_hwdec)
            self._set_opt_best_effort("keep-open", "no")
            self._set_opt_best_effort("idle", "yes")
            self._set_opt_best_effort("osc", "no")
            self._set_opt_best_effort("osd-level", "0")
            self._set_opt_best_effort("osd-playing-msg", "")
            self._set_opt_best_effort("term-playing-msg", "")
            self._set_opt_best_effort("terminal", "no")
            if not self.require_render_context:
                self._set_opt_best_effort("force-window", "yes")
            self._set_opt_best_effort("demuxer-donate-buffer", "no")
            self._set_opt_best_effort("force-seekable", "yes")
            self._set_opt_best_effort("demuxer-seekable-cache", "yes")
            self._set_opt_best_effort("demuxer-max-back-bytes", eff_back_bytes)
            if eff_rtsp:
                self._set_opt_best_effort("rtsp-transport", eff_rtsp)

            truncate_mpv_log(eff_log_file)
            ensure_private_log_file(eff_log_file)
            self._set_opt_best_effort("log-file", eff_log_file)
            if self.debug:
                self._set_opt_best_effort("msg-level", "all=debug")

            if eff_arm_fast and arch in ("aarch64", "arm64"):
                self._set_opt_best_effort("profile", "fast")

            if ipc_path:
                self._set_opt_best_effort("input-ipc-server", ipc_path)
            if audio_device:
                self._set_opt_best_effort("audio-device", audio_device)
            if sub_off:
                self._set_opt_best_effort("sub-auto", "no")
                self._set_opt_best_effort("sid", "no")
                self._sub_forced_off = True
            elif sub_lang:
                self._set_opt_best_effort("sub-auto", "fuzzy")
                self._set_opt_best_effort("slang", sub_lang)
            if audio_lang:
                self._set_opt_best_effort("alang", audio_lang)
            if volume is not None:
                self._set_opt_best_effort("volume", f"{float(volume):g}")
            if user_agent:
                self._set_opt_best_effort("user-agent", user_agent)
            if referrer:
                self._set_opt_best_effort("referrer", referrer)
            script_opts = []
            if ytdl_enabled:
                self._set_opt_best_effort("ytdl", "yes")
                ypath = (ytdl_path or "").strip() or "yt-dlp"
                script_opts.append(f"ytdl_hook-ytdl_path={ypath}")
                if (ytdl_format or "").strip():
                    self._set_opt_best_effort("ytdl-format", (ytdl_format or "").strip())
                if (ytdl_raw_options or "").strip():
                    self._set_opt_best_effort("ytdl-raw-options", (ytdl_raw_options or "").strip())
            else:
                self._set_opt_best_effort("ytdl", "no")

            if not has_opt(accepted_flags, "--load-scripts"):
                self._set_opt_best_effort("load-scripts", "no")
            if self.debug:
                for tok in dropped_extra:
                    logger.info("libmpv ignoring extra arg %s", tok)
            # libmpv rejects the CLI-only script and script-opts-append
            # aliases. Supply native lists and retain the yt-dlp hook path.
            scripts = []
            for opt_name, opt_value in accepted_extra:
                if opt_name in ("script", "scripts"):
                    scripts.append(opt_value)
                elif opt_name in ("script-opts", "script-opts-append"):
                    script_opts.append(opt_value)
                else:
                    self._set_opt_best_effort(opt_name, opt_value)
            if scripts:
                self._set_opt_best_effort("scripts", os.pathsep.join(scripts))
            if script_opts:
                self._set_opt_best_effort("script-opts", ",".join(script_opts))

            if self.require_render_context:
                # Qt creates its FBO after mpv_initialize. Opening a VO during
                # initialization races that setup, even when starting idle.
                self._set_opt("force-window", "no")
                self._set_opt("vo", "libmpv")
                # The multi-pass chroma scaler can output black frames on
                # Mesa EGLFS even when render() succeeds. Keep hwdec independent.
                if not has_opt(accepted_flags, "--cscale"):
                    self._set_opt_best_effort("cscale", "bilinear")

            rc = int(self._lib.mpv_initialize(self._handle))
            if rc < 0:
                raise RuntimeError(f"mpv_initialize failed: {self._err(rc)}")
        except BaseException:
            self.terminate()
            raise

    def init_render_context(
        self,
        get_proc_address,
        on_frame_ready: Callable[[], None] | None = None,
    ) -> None:
        if self._have_render:
            return
        if self._lib is None or not self._handle:
            raise RuntimeError("mpv handle unavailable")

        cb_type = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)

        def _cb(_ctx, name):
            try:
                addr = get_proc_address(name)
                if addr:
                    return int(addr)
            except Exception:
                pass
            return 0

        self._gl_proc_cb = cb_type(_cb)
        self._gl_init_params = _MpvOpenGLInitParams(
            ctypes.cast(self._gl_proc_cb, ctypes.c_void_p),
            ctypes.c_void_p(),
            ctypes.c_void_p(),
        )
        params = (_MpvRenderParam * 3)()
        params[0] = _MpvRenderParam(
            _MPV_RENDER_PARAM_API_TYPE,
            ctypes.cast(self._api_type, ctypes.c_void_p),
        )
        params[1] = _MpvRenderParam(
            _MPV_RENDER_PARAM_OPENGL_INIT_PARAMS,
            ctypes.cast(ctypes.pointer(self._gl_init_params), ctypes.c_void_p),
        )
        params[2] = _MpvRenderParam(_MPV_RENDER_PARAM_INVALID, ctypes.c_void_p())
        rc = int(
            self._lib.mpv_render_context_create(
                ctypes.byref(self._render_ctx), self._handle, params
            )
        )
        if rc < 0:
            raise RuntimeError(f"mpv_render_context_create failed: {self._err(rc)}")

        if hasattr(self._lib, "mpv_render_context_set_update_callback"):
            update_cb_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p)

            def _on_update(_ctx) -> None:
                if callable(on_frame_ready):
                    try:
                        on_frame_ready()
                    except Exception:
                        pass

            self._update_cb = update_cb_type(_on_update)
            self._lib.mpv_render_context_set_update_callback(
                self._render_ctx, self._update_cb, ctypes.c_void_p()
            )
            self._has_update_callback = True
        else:
            self._has_update_callback = False
        self._have_render = True

    def has_update_callback(self) -> bool:
        return bool(getattr(self, "_has_update_callback", False))

    def render_context_ready(self) -> bool:
        return bool(self._have_render and self._render_ctx)

    def poll_render_update(self) -> int:
        if not self._have_render or self._lib is None or not self._render_ctx:
            return 0
        if hasattr(self._lib, "mpv_render_context_update"):
            try:
                return int(self._lib.mpv_render_context_update(self._render_ctx))
            except Exception:
                return 0
        return 0

    def render(self, *, fbo: int, width: int, height: int) -> None:
        if not self._have_render or self._lib is None or not self._render_ctx:
            return
        if width <= 0 or height <= 0:
            return
        updates = self.poll_render_update()
        fbo_state = _MpvOpenGLFBO(int(fbo), int(width), int(height), 0x8058)
        params = (_MpvRenderParam * 3)()
        params[0] = _MpvRenderParam(
            _MPV_RENDER_PARAM_OPENGL_FBO,
            ctypes.cast(ctypes.pointer(fbo_state), ctypes.c_void_p),
        )
        params[1] = _MpvRenderParam(
            _MPV_RENDER_PARAM_FLIP_Y,
            ctypes.cast(ctypes.pointer(self._flip_y), ctypes.c_void_p),
        )
        params[2] = _MpvRenderParam(_MPV_RENDER_PARAM_INVALID, ctypes.c_void_p())
        rc = self._lib.mpv_render_context_render(self._render_ctx, params)
        if rc < 0:
            raise RuntimeError(f"mpv_render_context_render failed: {self._err(rc)}")
        # Qt repaints (including the initial black clear) aren't evidence of
        # video progress. Count only completed libmpv frame updates.
        if updates & MPV_RENDER_UPDATE_FRAME:
            self.rendered_frames += 1

    def release_render_context(self) -> None:
        """Free the mpv render context; the owning GL context should be current."""
        try:
            if self._lib is not None and self._render_ctx:
                if hasattr(self._lib, "mpv_render_context_set_update_callback"):
                    try:
                        self._lib.mpv_render_context_set_update_callback(
                            self._render_ctx, ctypes.c_void_p(), ctypes.c_void_p()
                        )
                    except Exception:
                        pass
                self._lib.mpv_render_context_free(self._render_ctx)
        except Exception:
            pass
        self._render_ctx = ctypes.c_void_p()
        self._have_render = False
        self._has_update_callback = False
        self._update_cb = None

    def terminate(self) -> None:
        self.release_render_context()
        try:
            if self._lib is not None and self._handle:
                self._lib.mpv_terminate_destroy(self._handle)
        except Exception:
            pass
        self._handle = ctypes.c_void_p()


class SubprocessMpvEngine:
    """Subprocess ``mpv --idle=yes`` engine with UNIX socket IPC & idle option staging."""

    def __init__(
        self,
        *,
        wid: int = 0,
        ipc_path: str = "",
        staged: StagedMpvOptions | None = None,
        extra_args: list[str] | None = None,
        debug: bool = False,
        x11_bridge_mode: bool = False,
        arm_fast_profile: bool = False,
        machine: str | None = None,
        demuxer_max_back_bytes: str | None = None,
        rtsp_transport: str = "",
        hwdec: str | None = None,
        log_file: str = "/tmp/mpv.log",
        track_list_refresh_sec: float = 5.0,
        snapshot_cache_ttl_sec: float = 0.35,
        mpv_env: dict[str, str] | None = None,
        on_process_events: Callable[[], None] | None = None,
        on_rotate_log: Callable[[Callable[[str], None]], None] | None = None,
        popen_factory: Callable[..., Any] | None = None,
        spawn_settle_sec: float = 0.25,
        proc: Any = None,
        hang_after_sec: float = MPV_IPC_HANG_AFTER_SEC,
        hang_startup_grace_sec: float = MPV_IPC_HANG_STARTUP_GRACE_SEC,
        hang_probe_min_wait_sec: float = MPV_IPC_HANG_PROBE_MIN_WAIT_SEC,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.wid = int(wid)
        self.ipc_path = str(ipc_path or "").strip()
        self.staged = staged if staged is not None else StagedMpvOptions()
        self.extra_args = list(extra_args or [])
        self.debug = bool(debug)
        self.x11_bridge_mode = bool(x11_bridge_mode)
        self.arm_fast_profile = bool(arm_fast_profile)
        self.machine = machine
        self.demuxer_max_back_bytes = demuxer_max_back_bytes
        self.rtsp_transport = str(rtsp_transport or "").strip()
        self.hwdec = hwdec
        self.log_file = str(log_file or "/tmp/mpv.log").strip() or "/tmp/mpv.log"
        self.snapshot_cache_ttl_sec = max(0.0, float(snapshot_cache_ttl_sec))
        self._mpv_env = dict(mpv_env) if mpv_env is not None else None
        self._on_process_events = on_process_events
        self._on_rotate_log = on_rotate_log
        self._popen_factory = popen_factory or subprocess.Popen
        self._spawn_settle_sec = max(0.0, float(spawn_settle_sec))
        self.proc: Any = proc
        self._sub_forced_off = bool(self.staged.sub_off)
        self._track_list_cache = TrackListCache(refresh_sec=track_list_refresh_sec)
        self._snapshot_cache_ts = 0.0
        self._snapshot_cache_data: dict[str, object] | None = None
        # IPC hang watchdog. Everything below runs on the Qt main thread; the
        # fence is the Popen object the evidence was gathered against.
        self._clock: Callable[[], float] = clock or time.monotonic
        self.hang_after_sec = max(1.0, float(hang_after_sec))
        self.hang_startup_grace_sec = max(self.hang_after_sec, float(hang_startup_grace_sec))
        self.hang_probe_min_wait_sec = max(0.5, float(hang_probe_min_wait_sec))
        self.hang_kills = 0
        self._hang_recovered: dict[str, object] | None = None
        self._hang_reap_pending: list[Any] = []
        self._hang_probe_sock: socket.socket | None = None
        self._last_get_props_replied: set[str] | None = None
        self._loaded_path = ""
        self._props_socket: socket.socket | None = None
        self._props_endpoint: tuple[int, int] | None = None
        self._props_connected_at = self._clock()
        self._hang_reset(proc)

    # -- IPC hang watchdog -------------------------------------------------
    #
    # A wedged mpv core (seen with forced ``v4l2m2m-copy``) keeps its IPC
    # listener accepting while every client thread blocks forever, so each
    # fresh connection leaks one mpv thread and every blocking read stalls
    # the Qt main thread for its full timeout. Once one read gets no reply at
    # all, the engine stops issuing blocking IPC and watches a single
    # non-blocking probe connection instead. Only sustained silence on that
    # probe, past the startup grace, kills the process it was opened against.

    def _hang_reset(self, proc: Any) -> None:
        self._close_props_socket()
        self._hang_close_probe()
        self._hang_endpoint: tuple[int, int] | None = None
        self._hang_proc: Any = proc
        self._hang_spawned_at = self._clock()
        self._hang_ever_replied = False
        self._hang_suspect_since = 0.0
        self._hang_next_probe_at = 0.0
        self._hang_probe_backoff = 0.0
        self._hang_probe_connects = 0
        self._hang_probe_fail_count = 0
        self._hang_probe_first_fail_at = 0.0
        self._last_good_props: dict[str, object] = {}

    def _hang_close_probe(self) -> None:
        sock = self._hang_probe_sock
        self._hang_probe_sock = None
        self._hang_probe_sent_at = 0.0
        self._hang_probe_buf = b""
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def _hang_tracking(self) -> Any:
        """Return the live process the watchdog tracks, re-fencing on replacement."""
        proc = self.proc
        if proc is None:
            return None
        try:
            if proc.poll() is not None:
                return None
        except Exception:
            return None
        if self._hang_proc is not proc:
            self._hang_reset(proc)
        return proc

    def _note_ipc_reply(self) -> None:
        if self._hang_tracking() is None:
            return
        self._hang_ever_replied = True
        if self._hang_suspect_since > 0.0:
            logger.warning(
                "qt_shell_mpv_ipc_recovered pid=%s silent_sec=%.1f",
                getattr(self.proc, "pid", "?"),
                self._clock() - self._hang_suspect_since,
            )
        self._hang_suspect_since = 0.0
        self._reset_hang_probes()

    def _reset_hang_probes(self) -> None:
        self._hang_probe_backoff = 0.0
        self._hang_next_probe_at = 0.0
        self._hang_probe_fail_count = 0
        self._hang_probe_first_fail_at = 0.0
        self._hang_close_probe()

    def _note_ipc_silence(self, endpoint: tuple[int, int] | None) -> None:
        if self._hang_tracking() is None:
            return
        if self._hang_suspect_since <= 0.0:
            self._hang_endpoint = endpoint
            self._hang_suspect_since = self._clock()
            logger.warning(
                "qt_shell_mpv_ipc_unresponsive pid=%s", getattr(self.proc, "pid", "?")
            )

    def ipc_unresponsive_sec(self) -> float:
        """Seconds the tracked process has gone without any IPC reply, else 0."""
        if self._hang_suspect_since <= 0.0 or self._hang_proc is not self.proc:
            return 0.0
        return max(0.0, self._clock() - self._hang_suspect_since)

    def ipc_suspect(self) -> bool:
        return self._hang_suspect_since > 0.0 and self._hang_proc is self.proc

    def _hang_probe_backoff_next(self, now: float) -> None:
        """Record a failed probe (missing socket, refusal, full backlog, EOF)."""
        self._hang_close_probe()
        if self._hang_probe_fail_count <= 0:
            self._hang_probe_first_fail_at = now
        self._hang_probe_fail_count += 1
        self._hang_probe_backoff = min(5.0, max(1.0, self._hang_probe_backoff * 2.0))
        self._hang_next_probe_at = now + self._hang_probe_backoff

    def _poll_hang_probe(self) -> None:
        """Advance the single outstanding liveness probe without blocking."""
        if not self.ipc_suspect():
            return
        now = self._clock()
        # A listener can be replaced even during backoff or with a live
        # accepted connection. Probe the new inode on its own evidence.
        endpoint = self._ipc_endpoint()
        if endpoint is not None and endpoint != self._hang_endpoint:
            self._reset_hang_probes()
            self._hang_suspect_since = now
            self._hang_endpoint = endpoint
        sock = self._hang_probe_sock
        if sock is None:
            first_bind = not self._hang_ever_replied and self._hang_probe_connects == 0
            if not first_bind and now < self._hang_next_probe_at:
                return
            if endpoint is None:
                if now >= self._hang_next_probe_at:
                    self._hang_probe_backoff_next(now)
                return
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.setblocking(False)
            self._hang_probe_connects += 1
            try:
                sock.connect(self.ipc_path)
                sock.send(_HANG_PROBE_PAYLOAD)
            except OSError:
                try:
                    sock.close()
                except Exception:
                    pass
                self._hang_probe_backoff_next(now)
                return
            self._hang_probe_sock = sock
            self._hang_probe_sent_at = now
            self._hang_probe_buf = b""
        while True:
            try:
                chunk = sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                self._hang_probe_backoff_next(now)
                return
            if not chunk:
                # mpv closed the probe: not a reply, but not proof of a hang
                # either. Reconnect later instead of spinning on connects.
                self._hang_probe_backoff_next(now)
                return
            self._hang_probe_buf += chunk
            while b"\n" in self._hang_probe_buf:
                line, self._hang_probe_buf = self._hang_probe_buf.split(b"\n", 1)
                try:
                    obj = json.loads(line.decode("utf-8"))
                except Exception:
                    continue
                # Events and other clients' ids prove nothing about the core
                # answering requests; only our own reply does.
                if (
                    isinstance(obj, dict)
                    and obj.get("request_id") == _HANG_PROBE_REQUEST_ID
                    and "error" in obj
                ):
                    self._note_ipc_reply()
                    return

    def _reap_hung_procs(self) -> None:
        pending = []
        for proc in self._hang_reap_pending:
            try:
                if proc.poll() is None:
                    pending.append(proc)
            except Exception:
                pass
        self._hang_reap_pending = pending

    def check_ipc_health(self) -> bool:
        """Drive the hang watchdog; return True when a hung mpv was just killed."""
        self._reap_hung_procs()
        proc = self._hang_tracking()
        if proc is None or self._hang_suspect_since <= 0.0:
            return False
        self._poll_hang_probe()
        if not self.ipc_suspect():
            return False
        now = self._clock()
        silent_for = now - self._hang_suspect_since
        if silent_for < self.hang_after_sec:
            return False
        if not self._hang_ever_replied and (
            now - self._hang_spawned_at
        ) < self.hang_startup_grace_sec:
            return False
        probe_unanswered = self._hang_probe_sent_at > 0.0 and (
            now - self._hang_probe_sent_at
        ) >= self.hang_probe_min_wait_sec
        # A child that never binds, refuses, has a full backlog or drops each
        # probe never gets one outstanding; repeated failures over the same
        # minimum window are the evidence instead.
        probes_failing = self._hang_probe_fail_count >= 3 and (
            now - self._hang_probe_first_fail_at
        ) >= self.hang_probe_min_wait_sec
        if not (probe_unanswered or probes_failing):
            return False
        return self._kill_hung_proc(proc, silent_for)

    def _kill_hung_proc(self, proc: Any, silent_for: float) -> bool:
        if self.proc is not proc or self._hang_proc is not proc:
            return False
        pid = getattr(proc, "pid", None)
        path = str(self._last_good_props.get("path") or self._loaded_path or "").strip()
        last_good = dict(self._last_good_props)
        self._hang_close_probe()
        self._close_props_socket()
        self.proc = None
        self._hang_proc = None
        self._hang_suspect_since = 0.0
        self.invalidate_snapshot_cache()
        self._track_list_cache.clear()
        reaped = False
        # A wedged core ignores SIGTERM; keep the UI-thread wait short and let
        # check_ipc_health() reap a slow-dying process on later ticks.
        try:
            proc.terminate()
            proc.wait(timeout=0.05)
            reaped = True
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=0.2)
                reaped = True
            except Exception:
                pass
        if not reaped:
            self._hang_reap_pending.append(proc)
        # The stale socket still routes to the wedged listener if the kernel
        # has not let the process die yet; nothing should connect to it.
        if self._hang_endpoint is not None and self._ipc_endpoint() == self._hang_endpoint:
            try:
                os.remove(self.ipc_path)
            except Exception:
                pass
        self.hang_kills += 1
        self._hang_recovered = {
            "pid": pid,
            "silent_sec": round(float(silent_for), 3),
            "reaped": reaped,
            "path": path,
            "props": last_good,
            "ts": time.time(),
        }
        logger.warning(
            "qt_shell_mpv_ipc_hung_killed pid=%s silent_sec=%.1f reaped=%s probe_connects=%s",
            pid,
            silent_for,
            reaped,
            self._hang_probe_connects,
        )
        return True

    def _unresponsive_snapshot(self) -> dict[str, object]:
        last = self._last_good_props
        out = build_runtime_snapshot(
            initialized=True,
            error="mpv_ipc_unresponsive",
            volume=optional_float(last.get("volume")),
            mute=optional_bool(last.get("mute")),
            path=str(last.get("path") or self._loaded_path or ""),
            sample_detail="subprocess_runtime_ipc_unresponsive",
        )
        out["mpv_runtime_ipc_unresponsive_sec"] = round(self.ipc_unresponsive_sec(), 3)
        out["mpv_runtime_hang_kills"] = self.hang_kills
        return out

    def hang_snapshot(self) -> dict[str, object] | None:
        """Telemetry for a killed hung mpv until the next spawn or stop."""
        info = self._hang_recovered
        if not isinstance(info, dict) or self.proc is not None:
            return None
        last = info.get("props") if isinstance(info.get("props"), dict) else {}
        assert isinstance(last, dict)
        out = build_runtime_snapshot(
            initialized=True,
            error="mpv_ipc_hung",
            paused=optional_bool(last.get("pause")),
            time_pos=optional_float(last.get("time-pos")),
            duration=optional_float(last.get("duration")),
            volume=optional_float(last.get("volume")),
            mute=optional_bool(last.get("mute")),
            path=str(info.get("path") or ""),
            sample_detail="subprocess_runtime_ipc_hung",
        )
        out["mpv_runtime_hang_recovered"] = True
        out["mpv_runtime_hang_pid"] = info.get("pid")
        out["mpv_runtime_hang_kills"] = self.hang_kills
        return out

    def is_running(self) -> bool:
        try:
            return bool(self.proc is not None and self.proc.poll() is None)
        except Exception:
            return False

    def exited(self) -> bool:
        try:
            return bool(self.proc is not None and self.proc.poll() is not None)
        except Exception:
            return False

    def invalidate_snapshot_cache(self) -> None:
        self._snapshot_cache_ts = 0.0
        self._snapshot_cache_data = None

    def idle_snapshot(self) -> dict[str, object]:
        return build_runtime_snapshot(
            initialized=False,
            error="",
            volume=self.staged.volume,
            mute=self.staged.mute,
            core_idle=True,
            sample_detail="subprocess_runtime_idle",
        )

    def wait_for_ipc(self, timeout_sec: float = 2.5) -> bool:
        if not self.ipc_path:
            return False
        deadline = time.monotonic() + max(0.05, float(timeout_sec or 0.0))
        while time.monotonic() < deadline:
            if os.path.exists(self.ipc_path):
                return True
            if self.proc is not None:
                try:
                    if self.proc.poll() is not None:
                        return False
                except Exception:
                    return False
            if callable(self._on_process_events):
                try:
                    self._on_process_events()
                except Exception:
                    pass
            time.sleep(0.05)
        return os.path.exists(self.ipc_path)

    def ipc_batch_commands(
        self,
        commands: list[list[object]],
        *,
        timeout_sec: float = 2.0,
        wait_for_ipc: bool = True,
    ) -> list[dict[str, object]]:
        if not commands:
            return []
        if not self.ipc_path:
            raise RuntimeError("mpv_ipc_unavailable")
        if wait_for_ipc and not self.wait_for_ipc(timeout_sec=max(timeout_sec, 0.5)):
            raise RuntimeError("mpv_ipc_unavailable")
        self._poll_hang_probe()
        if self.ipc_unresponsive_sec() >= MPV_IPC_COMMAND_FAIL_FAST_SEC:
            # Every blocking attempt on a wedged mpv stalls the UI for the
            # full timeout and leaks an mpv client thread.
            raise RuntimeError("mpv_ipc_unresponsive")
        results: dict[int, dict[str, object]] = {}
        endpoint = self._ipc_endpoint()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            eff_timeout = max(0.2, float(timeout_sec or 0.0))
            client.settimeout(eff_timeout)
            client.connect(self.ipc_path)
            payload = b"".join(
                json.dumps(
                    {"command": list(cmd or []), "request_id": idx},
                    ensure_ascii=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                + b"\n"
                for idx, cmd in enumerate(commands)
            )
            client.sendall(payload)
            unnamed_idx = 0
            buf = b""
            deadline = time.monotonic() + eff_timeout
            while len(results) < len(commands) and time.monotonic() < deadline:
                remaining = max(0.05, deadline - time.monotonic())
                client.settimeout(remaining)
                try:
                    chunk = client.recv(65536)
                except TimeoutError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8"))
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    rid = obj.get("request_id")
                    if isinstance(rid, int) and 0 <= rid < len(commands):
                        results[rid] = obj
                    elif "error" in obj and "event" not in obj:
                        while unnamed_idx in results and unnamed_idx < len(commands):
                            unnamed_idx += 1
                        if unnamed_idx < len(commands):
                            results[unnamed_idx] = obj
                            unnamed_idx += 1
            if len(results) < len(commands):
                raise RuntimeError("mpv_ipc_no_response")
            return [results[idx] for idx in range(len(commands))]
        finally:
            try:
                client.close()
            except Exception:
                pass
            if results:
                self._note_ipc_reply()
            else:
                self._note_ipc_silence(endpoint)

    def ipc_request(
        self,
        command: list[object],
        *,
        timeout_sec: float = 2.0,
        wait_for_ipc: bool = True,
    ) -> dict[str, object]:
        responses = self.ipc_batch_commands(
            [list(command or [])],
            timeout_sec=timeout_sec,
            wait_for_ipc=wait_for_ipc,
        )
        if not responses or not isinstance(responses[0], dict):
            raise RuntimeError("mpv_ipc_invalid_response")
        return responses[0]

    def _ipc_endpoint(self) -> tuple[int, int] | None:
        try:
            info = os.stat(self.ipc_path)
            return info.st_dev, info.st_ino
        except OSError:
            return None

    def _check_props_endpoint(self) -> bool:
        endpoint = self._ipc_endpoint()
        if self._props_endpoint is not None and endpoint != self._props_endpoint:
            self._close_props_socket()
            self.invalidate_snapshot_cache()
            self._last_good_props.clear()
            self._track_list_cache.clear()
        self._props_endpoint = endpoint
        return endpoint is not None

    def _close_props_socket(self) -> None:
        client, self._props_socket = self._props_socket, None
        if client is not None:
            try:
                client.close()
            except OSError:
                pass

    def _read_props_batch(self, names, payload, timeout, results) -> None:
        client = self._props_socket
        if client is None:
            self._props_socket = client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(timeout)
            client.connect(self.ipc_path)
            self._props_connected_at = self._clock()
        client.settimeout(timeout)
        client.sendall(payload)
        deadline = time.monotonic() + timeout
        buf = b""
        while len(results) < len(names):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            client.settimeout(remaining)
            chunk = client.recv(65536)
            if not chunk:
                raise ConnectionResetError
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    obj = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(obj, dict) or "event" in obj:
                    continue
                rid = obj.get("request_id")
                if isinstance(rid, int) and 0 <= rid < len(names):
                    results[rid] = obj.get("data") if obj.get("error") == "success" else None

    def get_props(self, names: list[str], *, timeout_sec: float = 0.5) -> dict[str, object]:
        """Read properties in one connection.

        A property mpv answers with an error (unavailable, unsupported) reads
        as ``None``. No reply at all raises ``mpv_ipc_no_response``; which
        names did reply is left in ``_last_get_props_replied``.
        """
        self._last_get_props_replied = set()
        if not names:
            return {}
        self._hang_tracking()
        if not self.ipc_path or not self._check_props_endpoint():
            self._close_props_socket()
            self._note_ipc_silence(self._props_endpoint)
            raise RuntimeError("mpv_ipc_unavailable")
        results: dict[int, object] = {}
        payload = _SNAPSHOT_BATCHES.get(tuple(names)) or _property_batch(names)
        timeout = max(0.2, float(timeout_sec or 0.0))
        # Only retry a stale reused connection. A timeout belongs to the hang
        # watchdog. Discard partial batches before reusing request IDs.
        # Closing the listener leaves both its inode and accepted clients
        # intact. Periodically require a fresh connection and a real reply.
        if self._clock() - self._props_connected_at >= 1.0:
            self._close_props_socket()
        reused = self._props_socket is not None
        for _ in range(2 if reused else 1):
            try:
                self._read_props_batch(names, payload, timeout, results)
                break
            except OSError as exc:
                self._close_props_socket()
                if results or isinstance(exc, TimeoutError):
                    break
        if not results:
            self._note_ipc_silence(self._props_endpoint)
            raise RuntimeError("mpv_ipc_no_response")
        self._note_ipc_reply()
        self._last_get_props_replied = {names[idx] for idx in results}
        return {name: results.get(idx) for idx, name in enumerate(names)}

    def runtime_snapshot(self, max_age_sec: float | None = None) -> dict[str, object] | None:
        if self.check_ipc_health() or not self.is_running():
            return self.hang_snapshot() or self.idle_snapshot()
        if self.ipc_suspect():
            # Never publish a wedged player as healthy, and never block on it.
            return self._unresponsive_snapshot()

        ttl = self.snapshot_cache_ttl_sec if max_age_sec is None else max(0.0, float(max_age_sec))
        now = time.monotonic()
        if (
            isinstance(self._snapshot_cache_data, dict)
            and self._check_props_endpoint()
            and self._snapshot_cache_data is not None
            and self._clock() - self._props_connected_at < 1.0
            and (now - float(self._snapshot_cache_ts or 0.0)) <= ttl
        ):
            return self._snapshot_cache_data

        # Rotation is housekeeping: a dead or wedged IPC must not escape into
        # the caller's status path.
        try:
            if callable(self._on_rotate_log):
                self._on_rotate_log(
                    lambda p: (
                        ensure_private_log_file(p),
                        self.ipc_request(["set_property", "log-file", p]),
                    )
                )
        except Exception:
            pass

        self._last_get_props_replied = None
        try:
            cache = self._track_list_cache
            due = not cache.tracks or cache.ts <= 0 or now - cache.ts >= cache.refresh_sec
            props = self.get_props(list(_SNAPSHOT_WITH_TRACKS if due else SUBPROCESS_SNAPSHOT_PROPS))
        except Exception:
            if self.ipc_suspect():
                return self._unresponsive_snapshot()
            return None
        sample_detail = "subprocess_runtime_ipc"
        replied = self._last_get_props_replied
        if replied is not None:
            props = dict(props)
            missing = [name for name in SUBPROCESS_SNAPSHOT_PROPS if name not in replied]
            if "path" in replied:
                # mpv can advance its playlist without a RelayTV load command.
                new_path = str(props.get("path") or "")
                if new_path != self._loaded_path:
                    self._last_good_props.clear()
                    self._loaded_path = new_path
            for name in SUBPROCESS_SNAPSHOT_PROPS:
                if name in replied:
                    self._last_good_props[name] = props.get(name)
            if missing:
                # A reply that timed out part-way is not a sample of an idle
                # player: carry the last answered values for the gaps.
                sample_detail = "subprocess_runtime_ipc_partial"
                for name in missing:
                    props[name] = (None if name in {"sid", "sub-visibility", "seekable"}
                                   else self._last_good_props.get(name))

        paused = optional_bool(props.get("pause"))
        time_pos = optional_float(props.get("time-pos"))
        duration = optional_float(props.get("duration"))
        volume = optional_float(props.get("volume"))
        mute = optional_bool(props.get("mute"))
        core_idle = optional_bool(props.get("core-idle"))
        eof_reached = optional_bool(props.get("eof-reached"))
        path = str(props.get("path") or "").strip()
        current_vo = str(props.get("current-vo") or "").strip()
        current_ao = str(props.get("current-ao") or "").strip()
        hwdec_current = str(props.get("hwdec-current") or "").strip()
        aid = track_id(props.get("aid"))
        sid = _subtitle_id(props.get("sid"))
        playlist_pos = optional_int(props.get("playlist-pos"))
        playlist_count = optional_int(props.get("playlist-count"))
        demuxer_cache_state = props.get("demuxer-cache-state")

        def _fetch_tracks() -> object:
            if due:
                return props.get("track-list")
            # A playlist or audio selection change discovered in this batch.
            try:
                return self.get_props(["track-list"]).get("track-list")
            except Exception:
                return None

        if sample_detail == "subprocess_runtime_ipc_partial":
            # The core just stalled mid-batch; another blocking read would
            # only stall the UI again. Reuse what the cache already holds.
            cache = self._track_list_cache
            track_list = (cache.tracks if path and cache.path == path
                          and cache.selection == (aid, sid, playlist_pos) else None)
        else:
            track_list = self._track_list_cache.get_or_refresh(
                aid=aid, sid=sid, playlist_pos=playlist_pos,
                path=path,
                fetch_fn=_fetch_tracks,
            )

        out = build_runtime_snapshot(
            initialized=True,
            error="",
            paused=paused,
            time_pos=time_pos,
            duration=duration,
            volume=volume,
            mute=mute,
            core_idle=core_idle,
            eof_reached=eof_reached,
            path=path,
            current_vo=current_vo,
            current_ao=current_ao,
            hwdec_current=hwdec_current,
            aid=aid,
            sid=sid,
            sub_visibility=optional_bool(props.get("sub-visibility")),
            seekable=optional_bool(props.get("seekable")),
            playlist_pos=playlist_pos,
            playlist_count=playlist_count,
            track_list=track_list,
            demuxer_cache_state=demuxer_cache_state,
            sample_detail=sample_detail,
        )
        self._snapshot_cache_ts = time.monotonic()
        self._snapshot_cache_data = out
        return out

    def set_property(self, name: str, value: object) -> None:
        key = str(name or "").strip()
        if not key:
            raise RuntimeError("property name required")
        self.invalidate_snapshot_cache()
        key_lower = key.lower()
        if key_lower in ("aid", "sid", "sub-auto", "sub-visibility"):
            self._track_list_cache.invalidate()

        running = self.is_running()
        if running:
            result = self.ipc_request(["set_property", key, value])
            if result.get("error") != "success":
                raise RuntimeError(str(result.get("error") or "mpv_set_property_failed"))
        staged_ok = self.staged.apply_property(key_lower, value)
        if not running and not staged_ok:
            raise RuntimeError("mpv_not_running")
        if key_lower in ("sid", "sub-auto"):
            self._sub_forced_off = bool(self.staged.sub_off)

    def command_list(self, parts: list[object]) -> None:
        if not isinstance(parts, list) or not parts:
            raise RuntimeError("command_empty")
        self.invalidate_snapshot_cache()
        first = str(parts[0] or "").strip().lower()
        if first == "set_property" and len(parts) >= 3:
            self.set_property(str(parts[1] or ""), parts[2])
            return
        # playlist-clear keeps the current item playing, so only stop/quit
        # end the media this engine remembers.
        stop_like = first in ("stop", "quit")
        if not self.is_running():
            if stop_like:
                self._forget_media()
            raise RuntimeError("mpv_not_running")
        result = self.ipc_request(parts)
        if result.get("error") != "success":
            raise RuntimeError(str(result.get("error") or "mpv_command_failed"))
        if stop_like:
            self._forget_media()
        elif first in {"loadfile", "playlist-next", "playlist-prev"}:
            self._track_list_cache.clear()
            self._last_good_props.clear()

    def _forget_media(self) -> None:
        """Drop the stopped item so no later hang snapshot claims it is active."""
        self._hang_recovered = None
        self._loaded_path = ""
        self._last_good_props.clear()
        self._track_list_cache.clear()

    def spawn(
        self,
        stream_url: str,
        audio_url: str | None = None,
        start_pos: float | None = None,
        *,
        pause: bool | None = None,
    ) -> None:
        s = str(stream_url or "").strip()
        if not s:
            raise RuntimeError("stream_empty")
        self.invalidate_snapshot_cache()
        self._track_list_cache.clear()
        self._close_props_socket()
        if self.ipc_path:
            try:
                if os.path.exists(self.ipc_path):
                    os.remove(self.ipc_path)
            except Exception:
                pass

        mpv_env = dict(os.environ if self._mpv_env is None else self._mpv_env)
        if self.x11_bridge_mode:
            mpv_env.pop("WAYLAND_DISPLAY", None)

        # An idle shell may predate the latest quality setting. Update the
        # generated option before mpv opens its first file and selects tracks.
        extra = self.extra_args
        if self.staged.pi_hls_height is not None:
            prefix = "--script-opts-append=relaytv_pi_hls-height="
            extra = [
                f"{prefix}{self.staged.pi_hls_height}" if arg.startswith(prefix) else arg
                for arg in extra
            ]
        cmd = build_mpv_args(
            s,
            wid=self.wid,
            audio=(audio_url or None),
            start_pos=start_pos,
            ipc_path=(self.ipc_path or None),
            audio_device=self.staged.audio_device,
            sub_lang=self.staged.sub_lang,
            sub_off=self.staged.sub_off,
            audio_lang=self.staged.audio_lang,
            volume=self.staged.volume,
            mute=self.staged.mute,
            ytdl_enabled=self.staged.ytdl_enabled,
            ytdl_path=self.staged.ytdl_path,
            ytdl_format=self.staged.ytdl_format,
            ytdl_raw_options=self.staged.ytdl_raw_options,
            user_agent=self.staged.user_agent,
            referrer=self.staged.referrer,
            extra=extra,
            debug=self.debug,
            x11_bridge_mode=self.x11_bridge_mode,
            arm_fast_profile=self.arm_fast_profile,
            machine=self.machine,
            demuxer_max_back_bytes=self.demuxer_max_back_bytes,
            rtsp_transport=self.rtsp_transport,
            hwdec=effective_mpv_hwdec(self.hwdec, env=mpv_env),
            log_file=(self.staged.log_file or self.log_file),
            pause=pause,
        )
        self.proc = self._popen_factory(cmd, env=mpv_env)
        self._hang_reset(self.proc)
        self._hang_recovered = None
        self._loaded_path = s
        if self.debug:
            logger.info("qt-shell mpv spawn pid=%s wid=%s", getattr(self.proc, "pid", "?"), self.wid)
        if self._spawn_settle_sec > 0.0:
            time.sleep(self._spawn_settle_sec)
        if self.proc.poll() is not None:
            raise RuntimeError(f"mpv exited early rc={self.proc.returncode}")

    def load_stream(
        self,
        stream: str,
        audio: str | None = None,
        start_pos: float | None = None,
        *,
        options: dict[str, object] | None = None,
        pause: bool | None = False,
    ) -> None:
        stream_url = str(stream or "").strip()
        if not stream_url:
            raise RuntimeError("stream required")
        audio_url = str(audio or "").strip() or None if isinstance(audio, str) else None
        pos = optional_float(start_pos)

        self.invalidate_snapshot_cache()
        self._track_list_cache.clear()

        if not self.is_running():
            self.staged.merge_load_options(options)
            self.spawn(stream_url, audio_url, pos, pause=pause)
            self._sub_forced_off = bool(self.staged.sub_off)
            if not self.wait_for_ipc():
                raise RuntimeError("mpv_ipc_unavailable")
            return

        prop_updates, next_sub_off = compute_load_stream_property_updates(
            options,
            sub_forced_off=self._sub_forced_off,
        )

        command: list[object] = ["loadfile", stream_url, "replace"]
        load_opts: list[str] = []
        if pos is not None and pos > 0.0:
            load_opts.append(f"start={f'{pos:.3f}'.rstrip('0').rstrip('.')}")
        if audio_url:
            load_opts.append(format_loadfile_opt("audio-files-append", audio_url))
        if stream_url.lower().startswith(("rtsp://", "rtsps://")):
            load_opts.append("ytdl=no")
        if load_opts:
            command.extend(["-1", ",".join(load_opts)])

        batch_cmds: list[list[object]] = [
            ["set_property", prop_name, prop_val] for prop_name, prop_val in prop_updates
        ]
        if pause is True:
            batch_cmds.append(["set_property", "pause", True])
        load_cmd_index = len(batch_cmds)
        batch_cmds.append(command)
        if pause is False:
            batch_cmds.append(["set_property", "pause", False])

        responses = self.ipc_batch_commands(batch_cmds)
        for idx in range(load_cmd_index):
            res = responses[idx] if idx < len(responses) else {}
            if res.get("error") != "success":
                raise RuntimeError(str(res.get("error") or "mpv_set_property_failed"))
        self.staged.merge_load_options(options)
        self._sub_forced_off = next_sub_off
        load_res = responses[load_cmd_index] if load_cmd_index < len(responses) else {}
        if load_res.get("error") != "success":
            raise RuntimeError(str(load_res.get("error") or "mpv_loadfile_failed"))
        self._loaded_path = stream_url
        # No playback properties are valid for the replacement until it replies.
        self._last_good_props.clear()
        for idx in range(load_cmd_index + 1, len(batch_cmds)):
            res = responses[idx] if idx < len(responses) else {}
            if res.get("error") != "success":
                raise RuntimeError(str(res.get("error") or "mpv_set_property_failed"))

    def terminate(self) -> None:
        proc = self.proc
        self.proc = None
        self._hang_reset(None)
        self._hang_recovered = None
        self.invalidate_snapshot_cache()
        self._track_list_cache.clear()
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=2)
        except Exception:
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=1)
            except Exception:
                pass


class QtRuntimeController:
    """Control mailbox dispatcher with clock-step-safe ``request_id`` deduplication."""

    def __init__(
        self,
        *,
        control_file: str,
        engine: LibMpvEngine | SubprocessMpvEngine,
        on_overlay_toast: Callable[[dict[str, object]], None] | None = None,
        on_stream_loaded: Callable[[], None] | None = None,
    ) -> None:
        self.control_file = str(control_file or "").strip()
        self.engine = engine
        self._on_overlay_toast = on_overlay_toast
        self._on_stream_loaded = on_stream_loaded
        self._handling = False
        self._last_file_stat: tuple[int, int, int] | None = None
        self._recent_acks: OrderedDict[str, dict[str, object]] = OrderedDict()
        self.control_state: dict[str, object] = {
            "playback_instance": uuid.uuid4().hex,
            "last_ts": 0.0,
            "last_action": "",
            "last_request_id": "",
            "last_handled": None,
            "last_ok": None,
            "last_error": "",
        }

    @staticmethod
    def _normalize_control_payload(payload: dict[str, object]) -> dict[str, object]:
        normalized = dict(payload)
        if not str(normalized.get("action") or "").strip():
            cmd = normalized.get("command")
            args = normalized.get("args")
            if isinstance(cmd, list) and cmd:
                normalized["action"] = "command"
            elif isinstance(cmd, str) and cmd.strip():
                normalized["action"] = cmd.strip().lower()
                if isinstance(args, dict):
                    for k, v in args.items():
                        normalized.setdefault(k, v)
        if not str(normalized.get("request_id") or "").strip() and normalized.get("ts") is None:
            normalized["ts"] = time.time()
        return normalized

    def _remember_ack(self, request_id: str, ack: dict[str, object]) -> None:
        if not request_id:
            return
        self._recent_acks[request_id] = dict(ack)
        self._recent_acks.move_to_end(request_id)
        while len(self._recent_acks) > 64:
            self._recent_acks.popitem(last=False)

    def handle_control_request(self, payload: dict[str, object]) -> dict[str, object]:
        """Handle one socket control request and return a structured JSON ack."""
        if not isinstance(payload, dict):
            return {
                "ok": False,
                "result": None,
                "error": "invalid_payload",
                "request_id": "",
            }
        normalized = self._normalize_control_payload(payload)
        request_id = str(normalized.get("request_id") or "").strip()
        if request_id and request_id in self._recent_acks:
            cached = dict(self._recent_acks[request_id])
            cached["duplicate"] = True
            return cached
        handled = self.handle_control_payload(normalized)
        if not handled:
            if request_id and request_id == str(self.control_state.get("last_request_id") or ""):
                return {
                    "ok": bool(self.control_state.get("last_ok")),
                    "result": {"action": str(self.control_state.get("last_action") or "")},
                    "error": str(self.control_state.get("last_error") or ""),
                    "request_id": request_id,
                    "duplicate": True,
                }
            return {
                "ok": False,
                "result": None,
                "error": "control_busy_or_stale",
                "request_id": request_id,
            }
        ok = bool(self.control_state.get("last_ok"))
        err = str(self.control_state.get("last_error") or "")
        action = str(self.control_state.get("last_action") or "")
        ack: dict[str, object] = {
            "ok": ok,
            "result": {"action": action} if ok else None,
            "error": "" if ok else err,
            "request_id": request_id,
        }
        self._remember_ack(request_id, ack)
        return ack

    def handle_control_payload(self, payload: dict[str, object]) -> bool:
        if self._handling or not isinstance(payload, dict):
            return False

        request_id = str(payload.get("request_id") or "").strip()
        action_ts = optional_float(payload.get("ts")) or 0.0
        if request_id:
            if request_id == str(self.control_state.get("last_request_id") or ""):
                return False
        else:
            if action_ts <= float(self.control_state.get("last_ts") or 0.0):
                return False

        self._handling = True
        try:
            action = str(payload.get("action") or "").strip().lower()
            err = ""
            ok = True
            try:
                if "expected_instance" in payload:
                    if payload["expected_instance"] != self.control_state["playback_instance"]:
                        raise RuntimeError("superseded")
                    pos = payload.get("expected_playlist_pos")
                    if pos is not None:
                        if isinstance(self.engine, SubprocessMpvEngine):
                            current = self.engine.get_props(["playlist-pos"]).get("playlist-pos")
                        else:
                            current = self.engine._get_property_string("playlist-pos")
                        if optional_int(current) != pos:
                            raise RuntimeError("superseded")
                if action == "overlay_toast":
                    if not callable(self._on_overlay_toast):
                        raise RuntimeError("native_toast_unavailable")
                    self._on_overlay_toast(payload)
                elif action == "set_property":
                    self.engine.set_property(str(payload.get("name") or ""), payload.get("value"))
                elif action == "load_stream":
                    stream_url = str(payload.get("stream") or "").strip()
                    audio_url = str(payload.get("audio") or "").strip() or None
                    start_pos = optional_float(payload.get("start_pos"))
                    raw_options = payload.get("options")
                    options = raw_options if isinstance(raw_options, dict) else None
                    if "pause" in payload:
                        raw_pause = payload.get("pause")
                        if raw_pause is None:
                            pause = None
                        else:
                            parsed_pause = optional_bool(raw_pause)
                            pause = False if parsed_pause is None else parsed_pause
                    else:
                        pause = False
                    self.control_state["playback_instance"] = uuid.uuid4().hex
                    self.engine.load_stream(
                        stream_url,
                        audio_url,
                        start_pos,
                        options=options,
                        pause=pause,
                    )
                    if callable(self._on_stream_loaded):
                        self._on_stream_loaded()
                elif action == "command":
                    command = payload.get("command")
                    if not isinstance(command, list) or not command:
                        raise RuntimeError("command_empty")
                    if command[0] in {"stop", "playlist-next", "playlist-prev"} or (
                        command[0] == "loadfile" and (len(command) < 3 or command[2] == "replace")
                    ):
                        self.control_state["playback_instance"] = uuid.uuid4().hex
                    self.engine.command_list(command)
                else:
                    raise RuntimeError("invalid_action")
            except Exception as exc:
                ok = False
                err = f"{type(exc).__name__}: {exc}"

            # A request_id payload without ts must not reset the watermark and
            # replay older control-file payloads. A real ts is still adopted
            # even when earlier, so a backward clock step recovers.
            if action_ts > 0:
                self.control_state["last_ts"] = action_ts
            self.control_state["last_action"] = action
            self.control_state["last_request_id"] = request_id
            self.control_state["last_handled"] = time.time()
            self.control_state["last_ok"] = ok
            self.control_state["last_error"] = err
            return True
        finally:
            self._handling = False

    def handle_control_file(self) -> bool:
        if self._handling or not self.control_file:
            return False
        try:
            st = os.stat(self.control_file)
            file_sig = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
            if file_sig == self._last_file_stat:
                return False
            with open(self.control_file, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except FileNotFoundError:
            self._last_file_stat = None
            return False
        except Exception:
            return False
        if not isinstance(payload, dict):
            return False
        handled = self.handle_control_payload(payload)
        self._last_file_stat = file_sig
        return handled
