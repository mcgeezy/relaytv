# SPDX-License-Identifier: GPL-3.0-only
"""Unified Qt shell mpv engines, canonical snapshots, and control mailbox dispatcher.

Pure Python (no top-level PySide6 dependency) and environment-agnostic: all
configuration values are supplied explicitly by the caller.
"""

from __future__ import annotations

import ctypes
import ctypes.util
from dataclasses import dataclass
import json
import os
import platform
import socket
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping

from .debug import get_logger

logger = get_logger("qt_shell_engine")

MPV_LOG_MAX_BYTES = 2_000_000
MPV_RENDER_UPDATE_FRAME = 1
DEFAULT_SAFE_HWDEC = "auto-safe,v4l2m2m-copy"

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
    "playlist-pos",
    "playlist-count",
    "demuxer-cache-state",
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

SINGLETON_MPV_OPTIONS: tuple[str, ...] = (
    "--input-ipc-server",
    "--audio-file",
    "--audio-device",
    "--volume",
    "--mute",
    "--sub-auto",
    "--slang",
    "--osd-level",
    "--osd-playing-msg",
    "--term-playing-msg",
    "--osc",
    "--log-file",
    "--load-scripts",
    "--msg-level",
    "--profile",
    "--ytdl",
    "--script-opts",
    "--ytdl-format",
    "--ytdl-raw-options",
    "--user-agent",
    "--referrer",
    "--rtsp-transport",
    "--hwdec",
    "--hwdec-codecs",
    "--start",
    "--alang",
    "--sid",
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


def has_opt(args: list[str], opt: str) -> bool:
    neg = f"--no-{opt[2:]}" if opt.startswith("--") and len(opt) > 2 else ""
    return any(a == opt or a.startswith(opt + "=") or (neg and a == neg) for a in args)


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


def _singleton_option_key(token: str) -> str | None:
    for prefix in SINGLETON_MPV_OPTIONS:
        if token == prefix or token.startswith(prefix + "="):
            return prefix
        if prefix.startswith("--") and len(prefix) > 2 and token == f"--no-{prefix[2:]}":
            return prefix
    return None


def dedupe_mpv_args(base: list[str], extra: list[str] | None = None) -> list[str]:
    """Deduplicate singleton mpv options while letting operator ``extra`` win over ``base``."""
    extra_tokens = list(extra or [])
    extra_keys: set[str] = set()
    for token in extra_tokens:
        key = _singleton_option_key(token)
        if key is not None:
            extra_keys.add(key)

    # First pass over base: skip any singleton overridden by extra, keep first of remaining.
    seen_base: set[str] = set()
    filtered_base: list[str] = []
    for token in base:
        key = _singleton_option_key(token)
        if key is None:
            filtered_base.append(token)
            continue
        if key in extra_keys or key in seen_base:
            continue
        seen_base.add(key)
        filtered_base.append(token)

    # Pass over extra: last occurrence of a duplicate singleton wins (matching mpv CLI).
    last_extra_idx: dict[str, int] = {}
    for idx, token in enumerate(extra_tokens):
        key = _singleton_option_key(token)
        if key is not None:
            last_extra_idx[key] = idx

    filtered_extra: list[str] = []
    for idx, token in enumerate(extra_tokens):
        key = _singleton_option_key(token)
        if key is not None and last_extra_idx.get(key) != idx:
            continue
        filtered_extra.append(token)

    return filtered_base + filtered_extra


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
) -> list[str]:
    extra_tokens = list(extra or [])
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
        try:
            tid = int(row.get("id"))
            if tid > 0:
                item["id"] = tid
        except Exception:
            pass
        for key in ("src-id", "ff-index"):
            try:
                item[key] = int(row.get(key))
            except Exception:
                pass
        for key in ("lang", "language", "title", "name"):
            val = str(row.get(key) or "").strip()
            if val:
                item[key] = val
        if "selected" in row:
            item["selected"] = bool(row.get("selected"))
        if "default" in row:
            item["default"] = bool(row.get("default"))
        if item:
            out.append(item)
    return out


class TrackListCache:
    """Shared `(path, aid, refresh_sec)` track-list cache for both mpv engines."""

    def __init__(self, *, refresh_sec: float = 5.0) -> None:
        self.tracks: list[dict[str, object]] | None = None
        self.ts: float = 0.0
        self.aid: int | None = None
        self.path: str = ""
        self.refresh_sec: float = max(1.0, float(refresh_sec or 5.0))

    def clear(self) -> None:
        self.tracks = None
        self.ts = 0.0
        self.aid = None
        self.path = ""

    def invalidate(self) -> None:
        self.ts = 0.0

    def get_or_refresh(
        self,
        *,
        aid: int | None,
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
        should_refresh = self.tracks is None or self.ts <= 0.0
        if not should_refresh and path_norm != self.path:
            should_refresh = True
        if not should_refresh and aid is not None and aid != self.aid:
            should_refresh = True
        if not should_refresh and (current - float(self.ts or 0.0)) >= eff_refresh:
            should_refresh = True
        if should_refresh:
            normalized = normalize_track_list(fetch_fn())
            if normalized is not None:
                self.tracks = normalized
                self.ts = current
                self.aid = aid
                self.path = path_norm
            elif self.path != path_norm:
                self.tracks = None
                self.ts = 0.0
                self.aid = aid
                self.path = path_norm
        return self.tracks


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
    playlist_pos: int | None = None,
    playlist_count: int | None = None,
    track_list: list[dict[str, object]] | None = None,
    demuxer_cache_state: object = None,
    sample_detail: str = "",
) -> dict[str, object]:
    """Build the canonical ``mpv_runtime_*`` telemetry dictionary shared by all engines."""
    path_norm = str(path or "").strip()
    playback_active = bool(path_norm) and (core_idle is not True) and (eof_reached is not True)
    playback_started = bool(
        playback_active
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
        "mpv_runtime_playlist_pos": playlist_pos,
        "mpv_runtime_playlist_count": playlist_count,
        "mpv_runtime_track_list": track_list,
        "mpv_runtime_demuxer_cache_state": cache_state,
        "mpv_runtime_playback_active": playback_active,
        "mpv_runtime_stream_loaded": bool(path_norm),
        "mpv_runtime_playback_started": playback_started,
        "mpv_runtime_sample_detail": str(sample_detail or ""),
    }


def compute_load_stream_property_updates(
    options: dict[str, object] | None,
    *,
    sub_forced_off: bool = False,
) -> tuple[list[tuple[str, object]], bool]:
    """Translate an atomic ``load_stream`` options dict into ordered mpv property sets.

    Returns ``(property_updates, next_sub_forced_off)``.
    """
    if not isinstance(options, dict) or not options:
        return [], bool(sub_forced_off)

    updates: list[tuple[str, object]] = []
    next_sub_off = bool(sub_forced_off)

    if "user_agent" in options and options["user_agent"] is not None:
        updates.append(("user-agent", str(options["user_agent"])))
    if "referrer" in options and options["referrer"] is not None:
        updates.append(("referrer", str(options["referrer"])))
    if "ytdl_format" in options and options["ytdl_format"] is not None:
        updates.append(("ytdl-format", str(options["ytdl_format"])))
    if "ytdl_raw_options" in options and options["ytdl_raw_options"] is not None:
        updates.append(("ytdl-raw-options", str(options["ytdl_raw_options"])))
    if "audio_lang" in options and options["audio_lang"] is not None:
        updates.append(("alang", str(options["audio_lang"])))

    has_sub_off = "sub_off" in options and options["sub_off"] is not None
    has_sub_lang = "sub_lang" in options and options["sub_lang"] is not None
    sub_off_val = bool(options["sub_off"]) if has_sub_off else None
    sub_lang_str = str(options.get("sub_lang") or "").strip() if has_sub_lang else ""

    if sub_off_val is True:
        updates.append(("sub-auto", "no"))
        updates.append(("slang", ""))
        updates.append(("sid", "no"))
        next_sub_off = True
    elif sub_off_val is False:
        if sub_lang_str:
            updates.append(("sub-auto", "fuzzy"))
            updates.append(("slang", sub_lang_str))
            if next_sub_off:
                updates.append(("sid", "auto"))
        else:
            updates.append(("slang", ""))
            if next_sub_off:
                updates.append(("sub-auto", "exact"))
                updates.append(("sid", "auto"))
        next_sub_off = False
    elif has_sub_lang:
        if sub_lang_str:
            updates.append(("sub-auto", "fuzzy"))
            updates.append(("slang", sub_lang_str))
            if next_sub_off:
                updates.append(("sid", "auto"))
            next_sub_off = False
        else:
            updates.append(("slang", ""))
            if next_sub_off:
                updates.append(("sub-auto", "exact"))
                updates.append(("sid", "auto"))
                next_sub_off = False

    if "audio_device" in options and options["audio_device"] is not None:
        audio_dev = str(options["audio_device"]).strip()
        updates.append(("audio-device", audio_dev if audio_dev else "auto"))
    if "volume" in options and options["volume"] is not None:
        vol = optional_float(options["volume"])
        if vol is not None:
            updates.append(("volume", vol))
    if "mute" in options and options["mute"] is not None:
        mute_val = optional_bool(options["mute"])
        if mute_val is not None:
            updates.append(("mute", mute_val))

    return updates, next_sub_off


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
            elif text in ("fuzzy", "exact", "all"):
                self.sub_off = False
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
        self._sub_forced_off = False
        self._track_list_cache: list[dict[str, object]] | None = None
        self._track_list_cache_ts = 0.0
        self._track_list_cache_aid: int | None = None
        self._track_list_cache_path = ""

    def _bind_api(self) -> None:
        if self._lib is not None:
            return
        lib_path = _find_libmpv()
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
        self._lib.mpv_render_context_render.restype = None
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
        self._command(*items)

    def load_stream(
        self,
        stream: str,
        audio: str | None = None,
        start_pos: float | None = None,
        *,
        options: dict[str, object] | None = None,
    ) -> None:
        s = str(stream or "").strip()
        if not s:
            raise RuntimeError("stream required")

        if isinstance(options, dict) and options:
            updates, next_sub_off = compute_load_stream_property_updates(
                options,
                sub_forced_off=bool(getattr(self, "_sub_forced_off", False)),
            )
            for prop_name, prop_val in updates:
                self.set_property(prop_name, prop_val)
            self._sub_forced_off = next_sub_off

        self._track_list_cache = None
        self._track_list_cache_ts = 0.0

        a = str(audio or "").strip() if isinstance(audio, str) else ""
        pos = optional_float(start_pos)
        load_opts: list[str] = []
        if pos is not None and pos > 0.0:
            load_opts.append(f"start={f'{pos:.3f}'.rstrip('0').rstrip('.')}")
        if a:
            load_opts.append(format_loadfile_opt("audio-files-append", a))
        if s.lower().startswith(("rtsp://", "rtsps://")):
            load_opts.append("ytdl=no")
        if load_opts:
            self._command("loadfile", s, "replace", "-1", ",".join(load_opts))
            return
        self._command("loadfile", s, "replace")

    def set_property(self, name: str, value: object) -> None:
        key = str(name or "").strip()
        if not key:
            raise RuntimeError("property name required")
        key_lower = key.lower()
        if key_lower == "sid":
            text = str(value or "").strip().lower()
            self._sub_forced_off = (value is False) or (text in ("no", "0", "false"))
        elif key_lower == "sub-auto":
            text = str(value or "").strip().lower()
            if text == "no":
                self._sub_forced_off = True
            elif text in ("fuzzy", "exact", "all"):
                self._sub_forced_off = False
        if key_lower in ("aid", "sid", "sub-auto"):
            self._track_list_cache_ts = 0.0

        setter = (
            getattr(self._lib, "mpv_set_property_string", None) if self._lib is not None else None
        )
        arg = self._command_arg(value)
        if setter is not None and self._handle:
            rc = int(setter(self._handle, _as_c_str(key), _as_c_str(arg)))
            if rc < 0:
                raise RuntimeError(f"set_property {key}={arg} failed: {self._err(rc)}")
            return
        self._command("set", key, arg)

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
        path: str,
        read_node,
        refresh_sec: float | None = None,
    ) -> list[dict[str, object]] | None:
        cache = TrackListCache(
            refresh_sec=float(
                refresh_sec
                if refresh_sec is not None
                else getattr(self, "_track_list_refresh_sec", 5.0)
            )
        )
        cache.tracks = getattr(self, "_track_list_cache", None)
        cache.ts = float(getattr(self, "_track_list_cache_ts", 0.0) or 0.0)
        cache.aid = getattr(self, "_track_list_cache_aid", None)
        cache.path = str(getattr(self, "_track_list_cache_path", "") or "")
        tracks = cache.get_or_refresh(
            aid=aid,
            path=path,
            fetch_fn=lambda: read_node("track-list"),
        )
        self._track_list_cache = cache.tracks
        self._track_list_cache_ts = cache.ts
        self._track_list_cache_aid = cache.aid
        self._track_list_cache_path = cache.path
        return tracks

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
        aid = optional_int(_read("aid"))
        playlist_pos = optional_int(_read("playlist-pos"))
        playlist_count = optional_int(_read("playlist-count"))
        track_list = self._runtime_track_list(aid=aid, path=path, read_node=_read_node)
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
        eff_hwdec = effective_mpv_hwdec(
            hwdec if hwdec is not None else getattr(self, "_default_hwdec", None)
        )

        # Ensure libmpv renders into our Qt OpenGL context, not a native window.
        self._set_opt("vo", "libmpv")
        self._set_opt_best_effort("gpu-api", "opengl")
        if eff_hwdec and not has_opt(eff_extra, "--hwdec"):
            self._set_opt_best_effort("hwdec", eff_hwdec)
        self._set_opt_best_effort("keep-open", "no")
        self._set_opt_best_effort("idle", "yes")
        self._set_opt_best_effort("osc", "no")
        self._set_opt_best_effort("osd-level", "0")
        self._set_opt_best_effort("osd-playing-msg", "")
        self._set_opt_best_effort("term-playing-msg", "")
        self._set_opt_best_effort("terminal", "no")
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
        if ytdl_enabled:
            self._set_opt_best_effort("ytdl", "yes")
            ypath = (ytdl_path or "").strip() or "yt-dlp"
            self._set_opt_best_effort("script-opts", f"ytdl_hook-ytdl_path={ypath}")
            if (ytdl_format or "").strip():
                self._set_opt_best_effort("ytdl-format", (ytdl_format or "").strip())
            if (ytdl_raw_options or "").strip():
                self._set_opt_best_effort("ytdl-raw-options", (ytdl_raw_options or "").strip())
        else:
            self._set_opt_best_effort("ytdl", "no")

        if not has_opt(eff_extra, "--load-scripts"):
            self._set_opt_best_effort("load-scripts", "no")
        blocked_extra = {
            "wid",
            "vo",
            "gpu-context",
            "gpu-api",
            "wayland-display",
            "x11-display",
        }
        for tok in eff_extra:
            t = str(tok or "").strip()
            if not t.startswith("--"):
                continue
            body = t[2:]
            if not body:
                continue
            if "=" in body:
                k, v = body.split("=", 1)
                if k in blocked_extra:
                    if self.debug:
                        logger.info("libmpv ignoring extra arg --%s=...", k)
                    continue
                if k:
                    self._set_opt_best_effort(k, v)
                continue
            if body.startswith("no-") and len(body) > 3:
                k = body[3:]
                if k in blocked_extra:
                    if self.debug:
                        logger.info("libmpv ignoring extra arg --no-%s", k)
                    continue
                self._set_opt_best_effort(k, "no")
                continue
            if body in blocked_extra:
                if self.debug:
                    logger.info("libmpv ignoring extra arg --%s", body)
                continue
            self._set_opt_best_effort(body, "yes")

        rc = int(self._lib.mpv_initialize(self._handle))
        if rc < 0:
            raise RuntimeError(f"mpv_initialize failed: {self._err(rc)}")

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
        self.poll_render_update()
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
        self._lib.mpv_render_context_render(self._render_ctx, params)

    def terminate(self) -> None:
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
            results: dict[int, dict[str, object]] = {}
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

    def get_props(self, names: list[str], *, timeout_sec: float = 0.5) -> dict[str, object]:
        if not self.ipc_path or not os.path.exists(self.ipc_path):
            raise RuntimeError("mpv_ipc_unavailable")
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            eff_timeout = max(0.2, float(timeout_sec or 0.0))
            client.settimeout(eff_timeout)
            client.connect(self.ipc_path)
            payload = b"".join(
                json.dumps(
                    {"command": ["get_property", name], "request_id": idx},
                    ensure_ascii=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                + b"\n"
                for idx, name in enumerate(names)
            )
            client.sendall(payload)
            results: dict[int, object] = {}
            buf = b""
            deadline = time.monotonic() + eff_timeout
            while len(results) < len(names) and time.monotonic() < deadline:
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
                    if isinstance(rid, int) and 0 <= rid < len(names):
                        results[rid] = obj.get("data") if obj.get("error") == "success" else None
            return {name: results.get(idx) for idx, name in enumerate(names)}
        finally:
            try:
                client.close()
            except Exception:
                pass

    def runtime_snapshot(self, max_age_sec: float | None = None) -> dict[str, object] | None:
        if not self.is_running():
            return self.idle_snapshot()

        ttl = self.snapshot_cache_ttl_sec if max_age_sec is None else max(0.0, float(max_age_sec))
        now = time.monotonic()
        if (
            isinstance(self._snapshot_cache_data, dict)
            and (now - float(self._snapshot_cache_ts or 0.0)) <= ttl
        ):
            return self._snapshot_cache_data

        if callable(self._on_rotate_log):
            self._on_rotate_log(
                lambda p: (
                    ensure_private_log_file(p),
                    self.ipc_request(["set_property", "log-file", p]),
                )
            )

        try:
            props = self.get_props(list(SUBPROCESS_SNAPSHOT_PROPS))
        except Exception:
            return None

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
        aid = optional_int(props.get("aid"))
        playlist_pos = optional_int(props.get("playlist-pos"))
        playlist_count = optional_int(props.get("playlist-count"))
        demuxer_cache_state = props.get("demuxer-cache-state")

        def _fetch_tracks() -> object:
            try:
                return self.get_props(["track-list"]).get("track-list")
            except Exception:
                return None

        track_list = self._track_list_cache.get_or_refresh(
            aid=aid,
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
            playlist_pos=playlist_pos,
            playlist_count=playlist_count,
            track_list=track_list,
            demuxer_cache_state=demuxer_cache_state,
            sample_detail="subprocess_runtime_ipc",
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
        staged_ok = self.staged.apply_property(key_lower, value)
        if key_lower in ("sid", "sub-auto"):
            self._sub_forced_off = bool(self.staged.sub_off)
        if key_lower in ("aid", "sid", "sub-auto"):
            self._track_list_cache.invalidate()

        if not self.is_running():
            if staged_ok:
                return
            raise RuntimeError("mpv_not_running")

        result = self.ipc_request(["set_property", key, value])
        if result.get("error") != "success":
            raise RuntimeError(str(result.get("error") or "mpv_set_property_failed"))

    def command_list(self, parts: list[object]) -> None:
        if not isinstance(parts, list) or not parts:
            raise RuntimeError("command_empty")
        self.invalidate_snapshot_cache()
        first = str(parts[0] or "").strip().lower()
        if first == "set_property" and len(parts) >= 3:
            self.set_property(str(parts[1] or ""), parts[2])
            return
        if not self.is_running():
            raise RuntimeError("mpv_not_running")
        result = self.ipc_request(parts)
        if result.get("error") != "success":
            raise RuntimeError(str(result.get("error") or "mpv_command_failed"))

    def spawn(
        self,
        stream_url: str,
        audio_url: str | None = None,
        start_pos: float | None = None,
    ) -> None:
        s = str(stream_url or "").strip()
        if not s:
            raise RuntimeError("stream_empty")
        self.invalidate_snapshot_cache()
        self._track_list_cache.clear()
        if self.ipc_path:
            try:
                if os.path.exists(self.ipc_path):
                    os.remove(self.ipc_path)
            except Exception:
                pass

        mpv_env = dict(os.environ if self._mpv_env is None else self._mpv_env)
        if self.x11_bridge_mode:
            mpv_env.pop("WAYLAND_DISPLAY", None)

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
            extra=self.extra_args,
            debug=self.debug,
            x11_bridge_mode=self.x11_bridge_mode,
            arm_fast_profile=self.arm_fast_profile,
            machine=self.machine,
            demuxer_max_back_bytes=self.demuxer_max_back_bytes,
            rtsp_transport=self.rtsp_transport,
            hwdec=effective_mpv_hwdec(self.hwdec, env=mpv_env),
            log_file=(self.staged.log_file or self.log_file),
        )
        self.proc = self._popen_factory(cmd, env=mpv_env)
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
    ) -> None:
        stream_url = str(stream or "").strip()
        if not stream_url:
            raise RuntimeError("stream required")
        audio_url = str(audio or "").strip() or None if isinstance(audio, str) else None
        pos = optional_float(start_pos)

        self.invalidate_snapshot_cache()
        self._track_list_cache.clear()
        self.staged.merge_load_options(options)

        if not self.is_running():
            self.spawn(stream_url, audio_url, pos)
            self._sub_forced_off = bool(self.staged.sub_off)
            if not self.wait_for_ipc():
                raise RuntimeError("mpv_ipc_unavailable")
            return

        prop_updates, next_sub_off = compute_load_stream_property_updates(
            options,
            sub_forced_off=self._sub_forced_off,
        )
        self._sub_forced_off = next_sub_off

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
        batch_cmds.append(command)
        responses = self.ipc_batch_commands(batch_cmds)
        for res in responses[:-1]:
            if res.get("error") != "success":
                raise RuntimeError(str(res.get("error") or "mpv_set_property_failed"))
        load_res = responses[-1] if responses else {}
        if load_res.get("error") != "success":
            raise RuntimeError(str(load_res.get("error") or "mpv_loadfile_failed"))

    def terminate(self) -> None:
        proc = self.proc
        self.proc = None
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
        self.control_state: dict[str, object] = {
            "last_ts": 0.0,
            "last_action": "",
            "last_request_id": "",
            "last_handled": None,
            "last_ok": None,
            "last_error": "",
        }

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
                    self.engine.load_stream(stream_url, audio_url, start_pos, options=options)
                    if callable(self._on_stream_loaded):
                        self._on_stream_loaded()
                elif action == "command":
                    command = payload.get("command")
                    if not isinstance(command, list) or not command:
                        raise RuntimeError("command_empty")
                    self.engine.command_list(command)
                else:
                    raise RuntimeError("invalid_action")
            except Exception as exc:
                ok = False
                err = f"{type(exc).__name__}: {exc}"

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
