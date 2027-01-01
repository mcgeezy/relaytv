# SPDX-License-Identifier: GPL-3.0-only
"""mpv UNIX socket IPC transport, property projection cache, and log parsers.

Extracts the mpv JSON IPC request/batch transport, TTL/linear-projection
property cache, command/property orchestration, and log tail / failure-reason
extractors out of ``player.py``.
"""

from __future__ import annotations

import errno
import json
import os
import platform
import re
import socket
import struct
import threading
import time
from collections import OrderedDict, deque
from contextlib import nullcontext
from typing import Any, Callable

from fastapi import HTTPException

MPV_MEDIA_PROP_KEYS: tuple[str, ...] = (
    "path",
    "time-pos",
    "duration",
    "eof-reached",
    "playlist-pos",
    "playlist-count",
    "track-list",
    "aid",
    "sid",
    "sub-visibility",
    "seekable",
    "paused-for-cache",
    "demuxer-cache-state",
)

LOG_SECRET_QUERY_RE = re.compile(
    r"(?i)\b(api_key|x-emby-token|x-jellyfin-token|x-plex-token|token|auth|sig|signature|user|username|usr|pass|passwd|password|pwd)=[^\s&\"'<>)\]]+"
)

MPV_ERROR_LINE_RE = re.compile(
    r"^\[[^\]]*\]\[(?P<level>[ef])\]\[(?P<src>[^\]]+)\]\s*(?P<msg>.+)$"
)
_MPV_HWDEC_PROBE_ERROR_RE = re.compile(
    r"(?i)(?:"
    r"cannot load lib(?:cuda|nvcuvid)"
    r"|could not dynamically load cuda"
    r"|vagetdrivername"
    r"|vainitialize\(?\)?\s*failed"
    r"|failed to initiali[sz]e vaapi"
    r"|no va display found"
    r"|vk_khr_video_decode"
    r"|hwaccel initiali[sz]ation returned error"
    r"|failed setup for format\s+(?:vulkan|vaapi|cuda|vdpau|drm_prime|qsv|nvdec)"
    r"|failed to create (?:vaapi|cuda|vulkan|vdpau) device"
    r"|failed to open vdpau backend"
    r"|vdp_device_create"
    r")"
)
_MPV_HWDEC_RECOVERY_RE = re.compile(
    r"^\[[^\]]*\]\[(?:v|i|status)\](?:"
    r"\[vd\]\s*(?:"
    r"Selected (?:decoder|codec):"
    r"|Using (?:software|hardware) decoding\b"
    r"|Falling back to software decoding\b"
    r"|Attempting next decoding method\b"
    r")"
    r"|\[cplayer\]\s*VO:\s*\["
    r")"
)


def is_arm_arch() -> bool:
    m = (platform.machine() or "").strip().lower()
    return m in ("aarch64", "arm64", "armv7l", "armv8l")


def mpv_ipc_retry_count(*, is_arm_arch_fn: Callable[[], bool] | None = None) -> int:
    raw = (os.getenv("RELAYTV_MPV_IPC_RETRIES") or "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except Exception:
            pass
    check_arm = is_arm_arch_fn or is_arm_arch
    return 2 if check_arm() else 1


def mpv_ipc_retry_backoff_sec(*, is_arm_arch_fn: Callable[[], bool] | None = None) -> float:
    raw = (os.getenv("RELAYTV_MPV_IPC_RETRY_BACKOFF_SEC") or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except Exception:
            pass
    check_arm = is_arm_arch_fn or is_arm_arch
    return 0.06 if check_arm() else 0.03


def mpv_poll_cache_ttl_sec(*, is_arm_arch_fn: Callable[[], bool] | None = None) -> float:
    raw = (os.getenv("RELAYTV_MPV_POLL_CACHE_SEC") or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except Exception:
            pass
    check_arm = is_arm_arch_fn or is_arm_arch
    return 1.0 if check_arm() else 0.08


def mpv_poll_cache_stale_sec(*, is_arm_arch_fn: Callable[[], bool] | None = None) -> float:
    raw = (os.getenv("RELAYTV_MPV_POLL_CACHE_STALE_SEC") or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except Exception:
            pass
    check_arm = is_arm_arch_fn or is_arm_arch
    return 3.0 if check_arm() else 1.2


def mpv_poll_ipc_timeout_sec(*, is_arm_arch_fn: Callable[[], bool] | None = None) -> float:
    raw = (os.getenv("RELAYTV_MPV_POLL_IPC_TIMEOUT_SEC") or "").strip()
    if raw:
        try:
            return max(0.1, float(raw))
        except Exception:
            pass
    check_arm = is_arm_arch_fn or is_arm_arch
    return 0.35 if check_arm() else 0.6


def cache_clear_media_state(
    prop_cache: dict[str, Any],
    key_ts: dict[str, float],
    *,
    lock: threading.Lock | None = None,
) -> None:
    """Drop per-item properties so a buffering stream never inherits outgoing media."""
    if lock is not None:
        with lock:
            for key in MPV_MEDIA_PROP_KEYS:
                prop_cache.pop(key, None)
                key_ts.pop(key, None)
        return
    for key in MPV_MEDIA_PROP_KEYS:
        prop_cache.pop(key, None)
        key_ts.pop(key, None)


def cache_merge_update(
    prop_cache: dict[str, Any],
    key_ts: dict[str, float],
    values: dict[str, Any],
    *,
    now: float | None = None,
) -> tuple[dict[str, Any], dict[str, float], float]:
    """Compute merged property cache dictionaries, clearing media keys on path switch."""
    ts = time.time() if now is None else float(now)
    incoming_path = values.get("path")
    incoming_path_text = incoming_path.strip() if isinstance(incoming_path, str) else ""
    merged = dict(prop_cache)
    merged_ts = dict(key_ts)
    cached_path = merged.get("path")
    cached_path_text = cached_path.strip() if isinstance(cached_path, str) else ""
    if (incoming_path_text and cached_path_text and incoming_path_text != cached_path_text) or (
        "playlist-pos" in values and "playlist-pos" in merged
        and values["playlist-pos"] != merged["playlist-pos"]
    ):
        for media_key in MPV_MEDIA_PROP_KEYS:
            merged.pop(media_key, None)
            merged_ts.pop(media_key, None)
    for k, v in values.items():
        key = str(k or "").strip()
        if not key:
            continue
        merged[key] = v
        merged_ts[key] = ts
    return merged, merged_ts, ts


def cache_get_many_from_snapshot(
    snap: dict[str, Any],
    snap_ts: dict[str, float],
    cache_ts: float,
    props: list[str],
    max_age_sec: float,
    *,
    project_playback: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Read fresh cached properties with optional linear ``time-pos`` projection."""
    if not props or max_age_sec <= 0:
        return {}
    ts = time.time() if now is None else float(now)
    if not snap_ts and (ts - float(cache_ts or 0.0)) > max_age_sec:
        return {}
    out: dict[str, Any] = {}
    for p in props:
        k = str(p or "").strip()
        if not k or k not in snap:
            continue
        key_age = ts - float(snap_ts.get(k, cache_ts) or 0.0)
        if key_age > max_age_sec:
            continue
        out[k] = snap.get(k)
    if project_playback and ("time-pos" in out):
        pos = out.get("time-pos")
        paused = snap.get("pause")
        core_idle = snap.get("core-idle")
        eof_reached = snap.get("eof-reached")
        if (
            isinstance(pos, (int, float))
            and not isinstance(pos, bool)
            and (paused is False)
            and (core_idle is not True)
            and (eof_reached is not True)
        ):
            pos_age = ts - float(snap_ts.get("time-pos", cache_ts) or 0.0)
            est = float(pos) + max(0.0, float(pos_age))
            dur = snap.get("duration")
            if isinstance(dur, (int, float)) and not isinstance(dur, bool):
                est = min(est, max(0.0, float(dur)))
            out["time-pos"] = est
    return out


class MpvPropertyCache:
    """Thread-safe mpv property cache with per-key TTL and linear time projection."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, Any] = {}
        self._key_ts: dict[str, float] = {}
        self._cache_ts: float = 0.0

    def invalidate(self) -> None:
        with self._lock:
            self._values.clear()
            self._key_ts.clear()
            self._cache_ts = 0.0

    def clear_media_state(self) -> None:
        cache_clear_media_state(self._values, self._key_ts, lock=self._lock)

    def update(self, values: dict[str, Any], *, now: float | None = None) -> None:
        if not isinstance(values, dict) or not values:
            return
        with self._lock:
            merged, merged_ts, ts = cache_merge_update(
                self._values, self._key_ts, values, now=now
            )
            self._values = merged
            self._key_ts = merged_ts
            self._cache_ts = ts

    def get_many(
        self,
        props: list[str],
        max_age_sec: float,
        *,
        project_playback: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not props or max_age_sec <= 0:
            return {}
        with self._lock:
            snap = dict(self._values)
            snap_ts = dict(self._key_ts)
            cache_ts = float(self._cache_ts or 0.0)
        return cache_get_many_from_snapshot(
            snap,
            snap_ts,
            cache_ts,
            props,
            max_age_sec,
            project_playback=project_playback,
            now=now,
        )

    def get(self, prop: str, max_age_sec: float, *, now: float | None = None):
        key = str(prop or "").strip()
        if not key:
            return None
        got = self.get_many(
            [key],
            max_age_sec=max_age_sec,
            project_playback=(key == "time-pos"),
            now=now,
        )
        if key in got:
            return got.get(key)
        return None


def scrub_mpv_log_line(line: str) -> str:
    scrubbed = re.sub(r"""(?i)(?:https?|rtsps?)://[^\s"'<>)\]]+""", "<url>", line)
    return LOG_SECRET_QUERY_RE.sub(r"\1=<redacted>", scrubbed)


def get_mpv_log_tail(log_file: str | None = None, *, lines: int = 80) -> list[str]:
    """Return last N scrubbed lines from the mpv log file when configured."""
    target = (
        (os.getenv("MPV_LOG_FILE") or "").strip()
        if log_file is None
        else str(log_file or "").strip()
    )
    if not target or not os.path.exists(target):
        return []
    max_lines = max(1, int(lines))
    try:
        # Tail efficiently from EOF to avoid full-file reads on frequent /status
        # polling (important on low-power hosts when mpv.log grows large).
        with open(target, "rb") as f:
            f.seek(0, os.SEEK_END)
            file_size = f.tell()
            if file_size <= 0:
                return []
            chunk_size = 8192
            remaining = file_size
            blocks: list[bytes] = []
            newline_count = 0
            while remaining > 0 and newline_count <= (max_lines + 1):
                step = min(chunk_size, remaining)
                remaining -= step
                f.seek(remaining, os.SEEK_SET)
                data = f.read(step)
                if not data:
                    break
                blocks.append(data)
                newline_count += data.count(b"\n")
            merged = b"".join(reversed(blocks))
        tail_lines = merged.decode("utf-8", errors="replace").splitlines()[-max_lines:]
        return [scrub_mpv_log_line(ln.rstrip("\n")) for ln in tail_lines]
    except Exception:
        return []


def read_mpv_failure_reason(
    log_path: str,
    *,
    start_offset: int = 0,
    tail_bytes: int = 65536,
) -> str:
    """Parse the most recent mpv error/fatal log line after ``start_offset``."""
    path = str(log_path or "").strip()
    if not path:
        return ""
    start = max(0, int(start_offset or 0))
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            # A rotated log restarts from zero; the old offset would then skip
            # past everything this play wrote.
            if start > size:
                start = 0
            handle.seek(max(start, size - tail_bytes))
            chunk = handle.read().decode("utf-8", "ignore")
    except Exception:
        return ""
    reason = ""
    probe_reason = ""
    for raw_line in chunk.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _MPV_HWDEC_RECOVERY_RE.match(line):
            # auto-safe logs [e] lines for unavailable GPU backends before
            # falling back cleanly; clear those recovered probe errors only.
            probe_reason = ""
            continue
        matched = MPV_ERROR_LINE_RE.match(line)
        if not matched:
            continue
        msg = matched.group("msg").strip()
        if not msg:
            continue
        msg = re.sub(r"https?://\S+", "<url>", msg)
        formatted = f"{matched.group('src')}: {msg}"[:300]
        if matched.group("level") == "e" and _MPV_HWDEC_PROBE_ERROR_RE.search(msg):
            probe_reason = formatted
        else:
            reason = formatted
    return reason or probe_reason


_IPC_REQUEST_ID_LOCK = threading.Lock()
_IPC_REQUEST_ID_SEQ = 0

_READONLY_IPC_COMMANDS: frozenset[str] = frozenset(
    {
        "get_property",
        "get_property_native",
        "get_property_string",
        "get_version",
    }
)

# Per-endpoint IPC backpressure and circuit-breaker bounds.
_IPC_MAX_ENDPOINTS = 64
_IPC_MAX_READ_IN_FLIGHT = 1
_IPC_MAX_CMD_IN_FLIGHT = 1
_IPC_SLOT_WAIT_SEC = 0.05
_IPC_BREAKER_BASE_COOLDOWN_SEC = 0.25
_IPC_BREAKER_MAX_COOLDOWN_SEC = 1.0
_IPC_HALF_OPEN_MAX_TIMEOUT_SEC = 0.5

_TLS = threading.local()


def _next_ipc_request_id() -> int:
    global _IPC_REQUEST_ID_SEQ
    with _IPC_REQUEST_ID_LOCK:
        _IPC_REQUEST_ID_SEQ += 1
        return _IPC_REQUEST_ID_SEQ


def _prepare_ipc_payload(payload: dict) -> tuple[dict, Any]:
    outgoing = dict(payload)
    if "request_id" in outgoing and outgoing["request_id"] is not None:
        req_id = outgoing["request_id"]
    else:
        req_id = _next_ipc_request_id()
        outgoing["request_id"] = req_id
    return outgoing, req_id


def _is_ipc_event_message(obj: Any, expected_ids: set[Any] | None = None) -> bool:
    if not isinstance(obj, dict) or "event" not in obj:
        return False
    if expected_ids and "request_id" in obj and obj["request_id"] in expected_ids:
        return False
    return True


def _is_readonly_ipc_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    cmd = payload.get("command")
    if isinstance(cmd, (list, tuple)) and cmd:
        return str(cmd[0] or "").strip().lower() in _READONLY_IPC_COMMANDS
    if isinstance(cmd, str):
        return cmd.strip().lower() in _READONLY_IPC_COMMANDS
    return False


def _normalize_ipc_endpoint_key(ipc_path: str) -> str:
    raw = str(ipc_path or "").strip()
    if not raw:
        return ""
    try:
        return os.path.abspath(raw)
    except Exception:
        return raw


def _stat_ipc_signature(ipc_path: str) -> tuple[int, int, int] | None:
    if not ipc_path:
        return None
    try:
        st = os.stat(ipc_path)
    except OSError:
        return None
    return (int(st.st_dev), int(st.st_ino), int(st.st_ctime_ns))


def _clone_ipc_exception(exc: BaseException) -> Callable[[], BaseException]:
    if isinstance(exc, HTTPException):
        code, detail, headers = exc.status_code, exc.detail, exc.headers
        return lambda: HTTPException(status_code=code, detail=detail, headers=headers)
    exc_type = type(exc)
    msg = str(exc)

    def _factory() -> BaseException:
        try:
            return exc_type(msg)
        except Exception:
            return RuntimeError(msg)

    return _factory


class _CoalescedRead:
    def __init__(self, epoch: int, props: tuple[str, ...]) -> None:
        self.epoch = epoch
        self.prop_index = {p: idx for idx, p in enumerate(props)}
        self.done = threading.Event()
        self.resps: list[dict] | None = None
        self.error_factory: Callable[[], BaseException] | None = None


class _LaneGate:
    """Independent concurrency cap and (for reads) short stall breaker."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.active_epoch = 0
        self.stall_clock_mono = 0.0
        self.open_until_mono = 0.0
        self.consecutive_stalls = 0
        self.half_open_probe_active = False

    def reset_breaker(self) -> None:
        self.open_until_mono = 0.0
        self.consecutive_stalls = 0


class _EndpointGeneration:
    """Per-(endpoint, socket-generation) independent read/cmd lanes and read fence."""

    def __init__(self, sig: tuple[int, int, int] | None) -> None:
        self.sig = sig
        self.cond = threading.Condition(threading.Lock())
        self.read_lane = _LaneGate()
        self.cmd_lane = _LaneGate()
        self.fresh_epoch = 0
        self.completed_write_epoch = 0
        self.active_read: _CoalescedRead | None = None
        self.retired = False

    @property
    def read_in_flight(self) -> int:
        return self.read_lane.in_flight

    @property
    def total_in_flight(self) -> int:
        return self.read_lane.in_flight + self.cmd_lane.in_flight

    def lane(self, is_readonly: bool) -> _LaneGate:
        return self.read_lane if is_readonly else self.cmd_lane

    def is_idle(self) -> bool:
        return (
            self.read_lane.in_flight <= 0
            and self.cmd_lane.in_flight <= 0
            and self.active_read is None
        )

    def release_slot(
        self,
        *,
        is_readonly: bool,
        is_probe: bool,
        stall_epoch: int,
        ok: bool,
        stalled: bool,
        missing: bool = False,
        peer_refused: bool = False,
    ) -> None:
        if not is_readonly:
            _bump_global_fence_epoch()
        with self.cond:
            lane = self.lane(is_readonly)
            lane.in_flight = max(0, lane.in_flight - 1)
            if is_probe:
                lane.half_open_probe_active = False
            if not is_readonly:
                self.fresh_epoch += 1
                if ok:
                    self.completed_write_epoch += 1
            now = time.monotonic()
            if missing:
                self.retired = True
                self.read_lane.reset_breaker()
            elif not is_readonly:
                if ok:
                    lane.stall_clock_mono = now
            elif ok:
                lane.stall_clock_mono = now
                lane.reset_breaker()
            elif stalled and not self.retired:
                if lane.consecutive_stalls <= stall_epoch:
                    lane.consecutive_stalls = stall_epoch + 1
                base_cd = max(0.01, float(_IPC_BREAKER_BASE_COOLDOWN_SEC))
                max_cd = max(base_cd, float(_IPC_BREAKER_MAX_COOLDOWN_SEC))
                # Bound the exponent before converting to float during prolonged outages.
                exponent = min(16, max(0, lane.consecutive_stalls - 1))
                cooldown = min(max_cd, base_cd * (2 ** exponent))
                lane.open_until_mono = max(lane.open_until_mono, now + cooldown)
            elif peer_refused and not self.retired:
                lane.reset_breaker()
            self.cond.notify_all()


_IPC_ENDPOINT_GATES_LOCK = threading.Lock()
_IPC_ENDPOINT_GATES: OrderedDict[str, _EndpointGeneration] = OrderedDict()
_LAST_ACTIVE_ENDPOINT_KEY = ""
_ENDPOINT_SWITCH_SEQ = 0
_GLOBAL_FENCE_EPOCH = 0


def _bump_global_fence_epoch(*, bump_all_gens: bool = False, write_completed: bool = False) -> int:
    global _GLOBAL_FENCE_EPOCH
    gens: list[_EndpointGeneration] = []
    with _IPC_ENDPOINT_GATES_LOCK:
        _GLOBAL_FENCE_EPOCH += 1
        val = _GLOBAL_FENCE_EPOCH
        if bump_all_gens:
            gens = list(_IPC_ENDPOINT_GATES.values())
    for g in gens:
        with g.cond:
            g.fresh_epoch += 1
            if write_completed:
                g.completed_write_epoch += 1
    return val


def _retire_generation(gen: _EndpointGeneration | None) -> None:
    if gen is None:
        return
    with gen.cond:
        gen.retired = True
        gen.read_lane.reset_breaker()
        gen.cmd_lane.reset_breaker()
        gen.cond.notify_all()


def _retire_ipc_endpoint(ipc_path: str) -> None:
    global _GLOBAL_FENCE_EPOCH
    key = _normalize_ipc_endpoint_key(ipc_path)
    if key:
        with _IPC_ENDPOINT_GATES_LOCK:
            _GLOBAL_FENCE_EPOCH += 1
            old = _IPC_ENDPOINT_GATES.pop(key, None)
        _retire_generation(old)


def _get_or_rotate_ipc_generation(
    ipc_path: str, sig: tuple[int, int, int] | None
) -> tuple[_EndpointGeneration, int]:
    global _LAST_ACTIVE_ENDPOINT_KEY, _ENDPOINT_SWITCH_SEQ, _GLOBAL_FENCE_EPOCH
    key = _normalize_ipc_endpoint_key(ipc_path)
    retired: list[_EndpointGeneration] = []
    with _IPC_ENDPOINT_GATES_LOCK:
        if key and key != _LAST_ACTIVE_ENDPOINT_KEY:
            if _LAST_ACTIVE_ENDPOINT_KEY:
                _ENDPOINT_SWITCH_SEQ += 1
                _GLOBAL_FENCE_EPOCH += 1
            _LAST_ACTIVE_ENDPOINT_KEY = key
        switch_seq = _ENDPOINT_SWITCH_SEQ
        cur = _IPC_ENDPOINT_GATES.get(key)
        if cur is not None and not cur.retired and cur.sig == sig:
            _IPC_ENDPOINT_GATES.move_to_end(key)
            return cur, switch_seq
        if cur is not None:
            _GLOBAL_FENCE_EPOCH += 1
            _IPC_ENDPOINT_GATES.pop(key, None)
            retired.append(cur)
        max_entries = max(4, int(_IPC_MAX_ENDPOINTS))
        if len(_IPC_ENDPOINT_GATES) >= max_entries:
            for k in [k for k, g in _IPC_ENDPOINT_GATES.items() if g.is_idle()]:
                if len(_IPC_ENDPOINT_GATES) < max_entries:
                    break
                retired.append(_IPC_ENDPOINT_GATES.pop(k))
            while len(_IPC_ENDPOINT_GATES) >= max_entries:
                retired.append(_IPC_ENDPOINT_GATES.popitem(last=False)[1])
        fresh = _EndpointGeneration(sig)
        _IPC_ENDPOINT_GATES[key] = fresh
    for old in retired:
        _retire_generation(old)
    return fresh, switch_seq


def reset_ipc_backpressure_state() -> None:
    """Clear endpoint breaker/coalescing state (test helper)."""
    global _LAST_ACTIVE_ENDPOINT_KEY, _ENDPOINT_SWITCH_SEQ, _GLOBAL_FENCE_EPOCH
    with _IPC_ENDPOINT_GATES_LOCK:
        gates = list(_IPC_ENDPOINT_GATES.values())
        _IPC_ENDPOINT_GATES.clear()
        _LAST_ACTIVE_ENDPOINT_KEY = ""
        _ENDPOINT_SWITCH_SEQ = 0
        _GLOBAL_FENCE_EPOCH += 1
    for g in gates:
        _retire_generation(g)


class _IpcSocketMissing(HTTPException):
    """Slot acquisition observed a missing endpoint before any bytes were sent."""


def _acquire_ipc_slot(
    ipc_path: str, *, is_readonly: bool, timeout: float
) -> tuple[_EndpointGeneration, bool, int, float]:
    if not ipc_path:
        raise HTTPException(
            status_code=409, detail="mpv IPC socket not available (is it playing?)"
        )
    call_deadline = time.monotonic() + max(0.01, float(timeout))
    slot_stall_window = max(0.005, float(_IPC_SLOT_WAIT_SEC))
    use_full_budget = (not is_readonly) or bool(getattr(_TLS, "fresh_read", False))

    for _ in range(3):
        sig = _stat_ipc_signature(ipc_path)
        if sig is None:
            _retire_ipc_endpoint(ipc_path)
            raise _IpcSocketMissing(
                status_code=409, detail="mpv IPC socket not available (is it playing?)"
            )
        gen, _ = _get_or_rotate_ipc_generation(ipc_path, sig)
        if not is_readonly:
            _bump_global_fence_epoch()
        with gen.cond:
            lane = gen.lane(is_readonly)
            lane_limit = max(
                1,
                int(_IPC_MAX_READ_IN_FLIGHT if is_readonly else _IPC_MAX_CMD_IN_FLIGHT),
            )
            waited = False
            while not gen.retired:
                if (
                    is_readonly
                    and lane.in_flight > 0
                    and lane.active_epoch < gen.completed_write_epoch
                ):
                    use_full_budget = True
                now = time.monotonic()
                remaining = call_deadline - now
                if waited and remaining < 0.005:
                    raise HTTPException(
                        status_code=409, detail="mpv IPC not available: mpv IPC timed out"
                    )
                if is_readonly and now < lane.open_until_mono:
                    raise HTTPException(
                        status_code=409,
                        detail="mpv IPC not available: endpoint temporarily unresponsive",
                    )
                if is_readonly and lane.consecutive_stalls > 0:
                    if lane.half_open_probe_active or lane.in_flight > 0:
                        raise HTTPException(
                            status_code=409,
                            detail="mpv IPC not available: recovery probe in flight",
                        )
                    lane.half_open_probe_active = True
                    lane.in_flight = 1
                    lane.active_epoch = gen.completed_write_epoch
                    lane.stall_clock_mono = now
                    eff = min(
                        max(0.01, remaining),
                        max(0.01, float(_IPC_HALF_OPEN_MAX_TIMEOUT_SEC)),
                    )
                    return gen, True, lane.consecutive_stalls, eff

                if lane.in_flight < lane_limit:
                    if lane.in_flight == 0:
                        lane.stall_clock_mono = now
                    lane.in_flight += 1
                    if is_readonly:
                        lane.active_epoch = gen.completed_write_epoch
                    else:
                        gen.fresh_epoch += 1
                    return gen, False, lane.consecutive_stalls, max(0.01, remaining)

                if remaining <= 0:
                    raise HTTPException(
                        status_code=409, detail="mpv IPC not available: mpv IPC timed out"
                    )
                waited = True
                if use_full_budget:
                    gen.cond.wait(timeout=remaining)
                else:
                    unanswered = max(0.0, now - lane.stall_clock_mono)
                    if unanswered >= slot_stall_window:
                        raise HTTPException(
                            status_code=409,
                            detail="mpv IPC not available: endpoint busy without progress",
                        )
                    gen.cond.wait(
                        timeout=min(remaining, max(0.001, slot_stall_window - unanswered))
                    )

    raise HTTPException(
        status_code=409, detail="mpv IPC not available: socket generation unstable"
    )


def _send_ipc_frames(
    ipc_path: str,
    encoded_data: bytes,
    *,
    is_readonly: bool,
    timeout: float,
    attempts: int | None,
    backoff: float | None,
    make_parser: Callable[[], tuple[Callable[[bytes], bool], Callable[[], tuple[Any, bool]]]],
    expected_pid: int | None = None,
    dispatch_guard: Callable | None = None,
) -> Any:
    if not ipc_path or _stat_ipc_signature(ipc_path) is None:
        _retire_ipc_endpoint(ipc_path)
        raise HTTPException(
            status_code=409, detail="mpv IPC socket not available (is it playing?)"
        )
    max_attempts = max(1, int(mpv_ipc_retry_count() if attempts is None else attempts))
    retry_backoff = min(
        1.0, mpv_ipc_retry_backoff_sec() if backoff is None else max(0.0, float(backoff))
    )
    req_timeout = max(0.01, float(timeout))
    overall_deadline = (
        time.monotonic() + req_timeout + min(0.5, retry_backoff * max(0, max_attempts - 1))
    )
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        rem_overall = overall_deadline - time.monotonic()
        if attempt > 0 and rem_overall <= 0:
            break
        attempt_timeout = (
            req_timeout if attempt == 0 else min(req_timeout, max(0.01, rem_overall))
        )
        on_line, finalize = make_parser()
        try:
            gen, is_probe, stall_epoch, eff_timeout = _acquire_ipc_slot(
                ipc_path, is_readonly=is_readonly, timeout=attempt_timeout
            )
        except _IpcSocketMissing as exc:
            # The listener may already have rebound. Retry based on the
            # failed acquisition, without racing it against another stat.
            if attempt > 0 and attempt + 1 < max_attempts:
                last_exc = FileNotFoundError(errno.ENOENT, exc.detail)
                if retry_backoff > 0:
                    sleep_for = min(retry_backoff, max(0.0, overall_deadline - time.monotonic()))
                    if sleep_for <= 0:
                        break
                    time.sleep(sleep_for)
                continue
            raise
        deadline = time.monotonic() + eff_timeout
        sent_bytes = False
        lease_ok = False
        lease_stalled = False
        lease_missing = False
        lease_refused = False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(max(0.01, deadline - time.monotonic()))
                s.connect(ipc_path)
                if expected_pid is not None:
                    # A replacement player can bind the same path while this
                    # request waits for a slot. Check the actual connected peer.
                    peercred = getattr(socket, "SO_PEERCRED", None)
                    if peercred is None:
                        raise HTTPException(status_code=409, detail="mpv IPC peer unavailable")
                    creds = s.getsockopt(socket.SOL_SOCKET, peercred, struct.calcsize("3i"))
                    if struct.unpack("3i", creds)[0] != expected_pid:
                        raise HTTPException(status_code=409, detail="mpv IPC peer changed")
                with dispatch_guard() if dispatch_guard else nullcontext():
                    sent_bytes = True
                    s.sendall(encoded_data)
                buf = b""
                done = False
                eof = False
                while not done:
                    while b"\n" in buf and not done:
                        raw_line, buf = buf.split(b"\n", 1)
                        done = on_line(raw_line)
                    if done:
                        break
                    if eof:
                        if buf.strip():
                            on_line(buf)
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("mpv IPC timed out")
                    s.settimeout(remaining)
                    chunk = s.recv(4096)
                    if not chunk:
                        eof = True
                        continue
                    buf += chunk
            out, lease_ok = finalize()
            return out
        except (OSError, ConnectionError, TimeoutError, socket.timeout) as exc:
            last_exc = exc
            err = getattr(exc, "errno", None)
            if err == errno.ENOENT:
                lease_missing = True
            elif err == errno.ECONNREFUSED:
                lease_refused = True
            elif (
                isinstance(exc, (TimeoutError, socket.timeout))
                or err in (errno.EAGAIN, errno.EWOULDBLOCK, errno.ETIMEDOUT)
                or time.monotonic() >= deadline
            ):
                lease_stalled = True
            if (
                lease_stalled
                or err in (errno.EMFILE, errno.ENFILE)
                or (sent_bytes and not is_readonly)
                or attempt + 1 >= max_attempts
            ):
                break
        finally:
            gen.release_slot(
                is_readonly=is_readonly,
                is_probe=is_probe,
                stall_epoch=stall_epoch,
                ok=lease_ok,
                stalled=lease_stalled,
                missing=lease_missing,
                peer_refused=lease_refused,
            )
        if retry_backoff > 0:
            sleep_for = min(retry_backoff, max(0.0, overall_deadline - time.monotonic()))
            if sleep_for <= 0:
                break
            time.sleep(sleep_for)
    assert last_exc is not None
    raise HTTPException(status_code=409, detail=f"mpv IPC not available: {last_exc}")


def mpv_ipc_request(
    ipc_path: str,
    payload: dict,
    *,
    timeout: float = 1.0,
    attempts: int | None = None,
    backoff: float | None = None,
    expected_pid: int | None = None,
    dispatch_guard: Callable | None = None,
) -> dict:
    """Send one JSON IPC command to mpv and return parsed JSON response."""
    outgoing, req_id = _prepare_ipc_payload(payload)
    expected_ids = {req_id}
    data = (json.dumps(outgoing) + "\n").encode("utf-8")

    def _make_parser():
        result: dict | None = None

        def _on_line(raw_line: bytes) -> bool:
            nonlocal result
            line = raw_line.strip()
            if not line:
                return False
            text = line.decode("utf-8", "replace")
            try:
                parsed = json.loads(text)
            except Exception:
                result = {"raw": text}
                return True
            if _is_ipc_event_message(parsed, expected_ids):
                return False
            if (
                isinstance(parsed, dict)
                and parsed.get("request_id") is not None
                and parsed["request_id"] != req_id
            ):
                return False
            result = parsed if isinstance(parsed, dict) else {"raw": text}
            return True

        return _on_line, lambda: (result if result is not None else {}, result is not None)

    return _send_ipc_frames(
        ipc_path,
        data,
        is_readonly=_is_readonly_ipc_payload(payload),
        timeout=timeout,
        attempts=attempts,
        backoff=backoff,
        make_parser=_make_parser,
        expected_pid=expected_pid,
        dispatch_guard=dispatch_guard,
    )


def mpv_ipc_request_many(
    ipc_path: str,
    payloads: list[dict],
    *,
    timeout: float = 1.5,
    attempts: int | None = None,
    backoff: float | None = None,
) -> list[dict]:
    """Send multiple IPC requests over a single UNIX socket connection."""
    if not payloads:
        return []
    prepared = [_prepare_ipc_payload(p) for p in payloads]
    encoded_batch = b"".join((json.dumps(p) + "\n").encode("utf-8") for p, _ in prepared)

    def _make_parser():
        pending_by_id: dict[Any, deque[int]] = {}
        for idx, (_, req_id) in enumerate(prepared):
            pending_by_id.setdefault(req_id, deque()).append(idx)
        expected_ids = set(pending_by_id.keys())
        results: list[dict | None] = [None] * len(prepared)
        received = 0

        def _assign_next_unmatched(entry: dict) -> None:
            nonlocal received
            for idx, current in enumerate(results):
                if current is None:
                    results[idx] = entry
                    queue = pending_by_id.get(prepared[idx][1])
                    if queue:
                        try:
                            queue.remove(idx)
                        except ValueError:
                            pass
                    received += 1
                    return

        def _on_line(raw_line: bytes) -> bool:
            nonlocal received
            line = raw_line.strip()
            if not line:
                return False
            try:
                parsed = json.loads(line.decode("utf-8", "replace"))
            except Exception:
                _assign_next_unmatched({"error": "parse_error"})
                return received >= len(prepared)
            if _is_ipc_event_message(parsed, expected_ids):
                return False
            if isinstance(parsed, dict) and parsed.get("request_id") is not None:
                queue = pending_by_id.get(parsed["request_id"])
                if queue:
                    results[queue.popleft()] = parsed
                    received += 1
                return received >= len(prepared)
            _assign_next_unmatched(
                parsed if isinstance(parsed, dict) else {"error": "parse_error"}
            )
            return received >= len(prepared)

        def _finalize() -> tuple[list[dict], bool]:
            if received == 0:
                return [], False
            return [
                r if r is not None else {"error": "missing_response"} for r in results
            ], True

        return _on_line, _finalize

    return _send_ipc_frames(
        ipc_path,
        encoded_batch,
        is_readonly=all(_is_readonly_ipc_payload(p) for p in payloads),
        timeout=timeout,
        attempts=attempts,
        backoff=backoff,
        make_parser=_make_parser,
    )


def execute_mpv_command(
    cmd_list: list,
    *,
    runtime_accepts_commands: Callable[[], bool],
    runtime_preferred: Callable[[], bool],
    runtime_requires_live_ipc: Callable[[], bool],
    seek_wait_sec: Callable[[], float],
    pause_wait_sec: Callable[[], float],
    submit_runtime_command: Callable[..., dict[str, Any]],
    ipc_request: Callable[[dict], dict],
) -> dict[str, Any]:
    command_name = str((list(cmd_list or [None])[0]) or "").strip().lower()
    is_write = bool(command_name) and command_name not in _READONLY_IPC_COMMANDS
    if is_write:
        _bump_global_fence_epoch(bump_all_gens=True)
    try:
        runtime_cmd_allowed = False
        runtime_timeout: float | None = None
        if command_name != "get_property":
            runtime_cmd_allowed = runtime_accepts_commands()
            if not runtime_cmd_allowed and runtime_preferred():
                try:
                    runtime_cmd_allowed = not runtime_requires_live_ipc()
                except Exception:
                    runtime_cmd_allowed = False
        if command_name == "seek":
            runtime_timeout = seek_wait_sec()
        elif (
            command_name == "set_property"
            and len(cmd_list or []) >= 3
            and str((cmd_list or [None, None])[1] or "").strip().lower() == "pause"
        ):
            runtime_timeout = pause_wait_sec()
        if runtime_cmd_allowed:
            return submit_runtime_command(cmd_list, timeout_sec=runtime_timeout)
        try:
            result = ipc_request({"command": cmd_list})
        except Exception:
            if runtime_cmd_allowed:
                return submit_runtime_command(cmd_list, timeout_sec=runtime_timeout)
            raise
        if isinstance(result, dict) and result.get("error") == "success":
            return result
        if runtime_cmd_allowed:
            return submit_runtime_command(cmd_list, timeout_sec=runtime_timeout)
        return result
    finally:
        if is_write:
            _bump_global_fence_epoch(bump_all_gens=True, write_completed=True)


def seek_absolute_with_retry(
    sec: float,
    *,
    command_fn: Callable[[list], dict],
    get_fn: Callable[[str], Any],
    tries: int = 25,
    delay: float = 0.12,
    tolerance: float = 1.0,
) -> bool:
    """Seek to absolute time with retries, only succeeding when mpv reports success."""
    if sec is None:
        return False
    try:
        target = float(sec)
    except Exception:
        return False
    if target <= 0.25:
        return False

    for _ in range(max(1, int(tries))):
        try:
            resp = command_fn(["seek", target, "absolute"])
            if isinstance(resp, dict) and resp.get("error") == "success":
                try:
                    cur = get_fn("time-pos")
                    if cur is None:
                        return True
                    curf = float(cur)
                    if abs(curf - target) <= float(tolerance) or curf >= (
                        target - float(tolerance)
                    ):
                        return True
                except Exception:
                    return True
        except Exception:
            pass
        time.sleep(float(delay))

    return False


def _coalesced_read(
    ipc_path: str,
    props: tuple[str, ...],
    *,
    fresh: bool,
    timeout_sec: float,
    cache_ok: list[bool],
    fetch_fn: Callable[[], list[dict]],
) -> list[dict]:
    """Run or join an exact/subset read on (endpoint, socket-generation) with epoch fence."""
    raw_path = str(ipc_path or "").strip()
    if not raw_path or not props:
        with _IPC_ENDPOINT_GATES_LOCK:
            start_fence = _GLOBAL_FENCE_EPOCH
        try:
            return fetch_fn()
        finally:
            with _IPC_ENDPOINT_GATES_LOCK:
                cache_ok[0] = _GLOBAL_FENCE_EPOCH == start_fence

    if fresh:
        _bump_global_fence_epoch()
    gen, start_switch_seq = _get_or_rotate_ipc_generation(
        raw_path, _stat_ipc_signature(raw_path)
    )
    join_flight: _CoalescedRead | None = None
    own_flight: _CoalescedRead | None = None
    with gen.cond:
        if fresh:
            gen.fresh_epoch += 1
            epoch = gen.fresh_epoch
        else:
            epoch = gen.fresh_epoch
            cur = gen.active_read
            if (
                cur is not None
                and cur.epoch == epoch
                and all(p in cur.prop_index for p in props)
            ):
                join_flight = cur
        if join_flight is None and (
            gen.active_read is None or gen.active_read.epoch < epoch
        ):
            own_flight = _CoalescedRead(epoch, props)
            gen.active_read = own_flight

    if join_flight is not None:
        cache_ok[0] = False
        wait_sec = max(0.01, float(timeout_sec))
        if not join_flight.done.wait(timeout=wait_sec):
            raise TimeoutError("mpv IPC coalesced read timed out")
        if join_flight.error_factory is not None:
            raise join_flight.error_factory()
        raw_resps = join_flight.resps or []
        if not raw_resps:
            return []
        return [
            raw_resps[join_flight.prop_index[p]]
            if join_flight.prop_index[p] < len(raw_resps)
            else {"error": "missing_response"}
            for p in props
        ]

    prev_fresh_tls = getattr(_TLS, "fresh_read", False)
    if fresh:
        _TLS.fresh_read = True
    try:
        resps = fetch_fn()
        if own_flight is not None:
            own_flight.resps = resps
        return resps
    except BaseException as exc:
        if own_flight is not None:
            own_flight.error_factory = _clone_ipc_exception(exc)
        raise
    finally:
        if fresh:
            _TLS.fresh_read = prev_fresh_tls
        cur_sig = _stat_ipc_signature(raw_path)
        with _IPC_ENDPOINT_GATES_LOCK:
            same_endpoint = _ENDPOINT_SWITCH_SEQ == start_switch_seq
        with gen.cond:
            if own_flight is not None and gen.active_read is own_flight:
                gen.active_read = None
            cache_ok[0] = (
                same_endpoint
                and (not gen.retired)
                and (gen.fresh_epoch == epoch)
                and (cur_sig == gen.sig)
            )
        if own_flight is not None:
            own_flight.done.set()


def get_property(
    prop: str,
    *,
    prefer_host: bool,
    live_ipc_required: bool,
    ipc_path: str = "",
    cache_ttl_sec: Callable[[], float],
    cache_stale_sec: Callable[[], float],
    cache_get: Callable[[str, float], Any],
    cache_update: Callable[[dict[str, Any]], None],
    host_property: Callable[[str], Any],
    runtime_supports_property: Callable[[str], bool],
    command_fn: Callable[[list], dict],
    project_property: Callable[[str, Any], Any],
):
    key = str(prop or "").strip()
    ttl_sec = cache_ttl_sec()
    if not prefer_host and not live_ipc_required and ttl_sec > 0:
        cached = cache_get(prop, ttl_sec)
        if cached is not None:
            return project_property(key, cached)
    host_val = host_property(prop) if prefer_host else None
    if prefer_host and (not live_ipc_required) and host_val is not None:
        if key:
            cache_update({key: host_val})
        return project_property(key, host_val)
    stale_sec = cache_stale_sec()
    cross_item_host = False
    if prefer_host and key in MPV_MEDIA_PROP_KEYS:
        host_path = host_property("path")
        host_path_text = host_path.strip() if isinstance(host_path, str) else ""
        cached_path = cache_get("path", max(stale_sec, ttl_sec))
        cached_path_text = cached_path.strip() if isinstance(cached_path, str) else ""
        cross_item_host = bool(
            host_path_text and cached_path_text and host_path_text != cached_path_text
        )
    if (
        prefer_host
        and (not live_ipc_required)
        and runtime_supports_property(key)
        and not cross_item_host
    ):
        cached = cache_get(prop, stale_sec)
        if cached is not None:
            return project_property(key, cached)

    cache_ok = [True]

    def _fallback():
        hv = host_property(prop)
        if hv is not None:
            if key and cache_ok[0]:
                cache_update({key: hv})
            return project_property(key, hv)
        if not cross_item_host:
            st = cache_get(prop, stale_sec)
            if st is not None:
                return project_property(key, st)
        return project_property(key, host_property(prop))

    try:
        resps = _coalesced_read(
            ipc_path,
            (key,) if key else (),
            fresh=False,
            timeout_sec=mpv_poll_ipc_timeout_sec(),
            cache_ok=cache_ok,
            fetch_fn=lambda: [command_fn(["get_property", prop])],
        )
        r = resps[0] if resps and isinstance(resps[0], dict) else {}
    except Exception:
        return _fallback()
    if isinstance(r, dict) and r.get("error") == "success" and "data" in r:
        val = r.get("data")
        if key and cache_ok[0]:
            cache_update({key: val})
        return project_property(key, val)
    return _fallback()


def get_properties_many(
    props: list[str],
    *,
    fresh: bool = False,
    prefer_host: bool,
    live_ipc_required: bool,
    ipc_path: str,
    runtime_snapshot: Callable[[], dict[str, Any] | None],
    host_properties: Callable[[list[str]], dict[str, Any]],
    runtime_supports_property: Callable[[str], bool],
    cache_ttl_sec: Callable[[], float],
    cache_stale_sec: Callable[[], float],
    poll_ipc_timeout_sec: Callable[[], float],
    cache_get_many: Callable[..., dict[str, Any]],
    cache_update: Callable[[dict[str, Any]], None],
    get_cached_path: Callable[[], Any],
    ipc_request_many: Callable[..., list[dict]],
    project_properties: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    normalized = [str(p or "").strip() for p in list(props or []) if str(p or "").strip()]
    if not normalized:
        return {}
    # Destructive playlist edits need one coherent answer. A subprocess
    # heartbeat may predate the handoff even when both fields are present.
    playlist_read = fresh and bool({"playlist-pos", "playlist-count"}.intersection(normalized))
    fresh_live_ipc = False
    if fresh and prefer_host and not live_ipc_required:
        snap = runtime_snapshot() or {}
        detail = str(snap.get("mpv_runtime_sample_detail") or "").strip().lower()
        if playlist_read or snap.get("mpv_runtime_initialized") is True:
            fresh_live_ipc = detail.startswith("subprocess_runtime") or (
                bool(ipc_path) and os.path.exists(ipc_path)
            )
    strict_playlist = playlist_read and (not prefer_host or fresh_live_ipc or live_ipc_required)
    host = host_properties(normalized) if prefer_host else {}
    if (
        prefer_host
        and (not live_ipc_required)
        and (not fresh_live_ipc)
        and all(host.get(p) is not None for p in normalized)
    ):
        cache_update(host)
        return project_properties(host)

    cross_item_host = False
    fresh_host: dict[str, Any] = {}
    if prefer_host:
        host_path = host.get("path")
        if host_path is None and "path" not in host:
            try:
                host_path = (host_properties(["path"]) or {}).get("path")
            except Exception:
                host_path = None
        host_path_text = host_path.strip() if isinstance(host_path, str) else ""
        cached_path = get_cached_path()
        cached_path_text = cached_path.strip() if isinstance(cached_path, str) else ""
        cross_item_host = bool(
            host_path_text and cached_path_text and host_path_text != cached_path_text
        )
        fresh_host = {k: v for k, v in host.items() if v is not None}
        if cross_item_host:
            if host_path_text:
                fresh_host = dict(fresh_host, path=host_path)
            if fresh_host:
                cache_update(fresh_host)

    if (
        not fresh
        and prefer_host
        and (not live_ipc_required)
        and all(runtime_supports_property(p) for p in normalized)
    ):
        stale = cache_get_many(
            normalized, max_age_sec=cache_stale_sec(), project_playback=True
        )
        out: dict[str, Any] = dict(host)
        for p in normalized:
            if cross_item_host and p in MPV_MEDIA_PROP_KEYS:
                continue
            if out.get(p) is None and stale.get(p) is not None:
                out[p] = stale.get(p)
        if all(out.get(p) is not None for p in normalized):
            if fresh_host and not cross_item_host:
                cache_update(fresh_host)
            return project_properties(out)

    # A recent IPC answer may legitimately be None (live duration, idle EOF).
    # Never reuse another item's telemetry or mask a stale subprocess heartbeat.
    if not fresh and not cross_item_host and (prefer_host or not live_ipc_required):
        cache_ttl = cache_ttl_sec()
        if cache_ttl > 0:
            cached = cache_get_many(
                normalized, max_age_sec=cache_ttl, project_playback=True
            )
            missing = [p for p in normalized if p not in fresh_host]
            # A positive cached value may come from an unverified host sample
            # or an optimistic write. Live reads must still verify those.
            if missing and all(
                p in cached and (
                    (cached[p] is None and p in {"duration", "eof-reached"})
                    or (not prefer_host and cached[p] is not None)
                )
                for p in missing
            ):
                return project_properties({**cached, **fresh_host})

    unique_props = tuple(dict.fromkeys(normalized))
    timeout_sec = poll_ipc_timeout_sec()
    cache_ok = [True]
    try:
        unique_resps = _coalesced_read(
            ipc_path,
            unique_props,
            fresh=fresh,
            timeout_sec=timeout_sec,
            cache_ok=cache_ok,
            fetch_fn=lambda: ipc_request_many(
                [{"command": ["get_property", p]} for p in unique_props],
                timeout=timeout_sec,
            ),
        )
    except Exception:
        if strict_playlist:
            return {}
        fallback_host = host_properties(normalized) if not prefer_host else host
        if any(v is not None for v in fallback_host.values()):
            if cache_ok[0]:
                cache_update(fallback_host)
            return project_properties(fallback_host)
        if fresh:
            return {}
        stale = cache_get_many(
            normalized, max_age_sec=cache_stale_sec(), project_playback=True
        )
        if cross_item_host and stale:
            stale = {k: v for k, v in stale.items() if k not in MPV_MEDIA_PROP_KEYS}
        return project_properties(stale) if stale else {}

    if unique_resps:
        by_prop = {
            p: (
                unique_resps[i]
                if i < len(unique_resps)
                else {"error": "missing_response"}
            )
            for i, p in enumerate(unique_props)
        }
        resps = [by_prop[p] for p in normalized]
    else:
        resps = []

    out = {}
    success_count = 0
    for p, r in zip(normalized, resps):
        if isinstance(r, dict) and r.get("error") == "success":
            out[p] = r.get("data")
            success_count += 1
        else:
            out[p] = None
    for p in normalized:
        if p not in out:
            out[p] = None
    if strict_playlist:
        # Retired bounds must never authorize edits on the next listener.
        if not cache_ok[0]:
            return {p: None for p in normalized}
        cache_update(out)
        return project_properties(out)
    if prefer_host:
        for p in normalized:
            if host.get(p) is not None and (not fresh_live_ipc or out.get(p) is None):
                out[p] = host.get(p)
        if cache_ok[0]:
            cache_update(out)
        return project_properties(out)
    host = host_properties(normalized) if any(v is None for v in out.values()) else {}
    if success_count <= 0:
        if any(v is not None for v in host.values()):
            if cache_ok[0]:
                cache_update(host)
            return project_properties(host)
    else:
        for p in normalized:
            if out.get(p) is None and host.get(p) is not None:
                out[p] = host.get(p)
    if cache_ok[0]:
        cache_update(out)
    return project_properties(out)
