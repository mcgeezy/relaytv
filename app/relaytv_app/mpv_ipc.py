# SPDX-License-Identifier: GPL-3.0-only
"""mpv UNIX socket IPC transport, property projection cache, and log parsers.

Extracts the mpv JSON IPC request/batch transport, TTL/linear-projection
property cache, command/property orchestration, and log tail / failure-reason
extractors out of ``player.py``.
"""

from __future__ import annotations

import json
import os
import platform
import re
import socket
import threading
import time
from collections import deque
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
    if incoming_path_text and cached_path_text and incoming_path_text != cached_path_text:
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


def mpv_ipc_request(
    ipc_path: str,
    payload: dict,
    *,
    timeout: float = 1.0,
    attempts: int | None = None,
    backoff: float | None = None,
) -> dict:
    """Send one JSON IPC command to mpv and return parsed JSON response.

    Missing socket / connection failures translate to HTTP 409 so UI polling
    and remote commands can handle "mpv not ready" gracefully.
    """
    if not ipc_path or not os.path.exists(ipc_path):
        raise HTTPException(
            status_code=409, detail="mpv IPC socket not available (is it playing?)"
        )

    outgoing, req_id = _prepare_ipc_payload(payload)
    expected_ids = {req_id}
    data = (json.dumps(outgoing) + "\n").encode("utf-8")
    max_attempts = max(1, int(mpv_ipc_retry_count() if attempts is None else attempts))
    retry_backoff = (
        mpv_ipc_retry_backoff_sec() if backoff is None else max(0.0, float(backoff))
    )
    last_exc: Exception | None = None
    result: dict | None = None
    for attempt in range(max_attempts):
        try:
            deadline = time.monotonic() + max(0.01, float(timeout))
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(max(0.01, deadline - time.monotonic()))
                s.connect(ipc_path)
                s.sendall(data)
                buf = b""
                result = None
                eof = False
                while result is None:
                    while b"\n" in buf:
                        raw_line, buf = buf.split(b"\n", 1)
                        line = raw_line.strip()
                        if not line:
                            continue
                        text = line.decode("utf-8", "replace")
                        try:
                            parsed = json.loads(text)
                        except Exception:
                            result = {"raw": text}
                            break
                        if _is_ipc_event_message(parsed, expected_ids):
                            continue
                        if (
                            isinstance(parsed, dict)
                            and "request_id" in parsed
                            and parsed["request_id"] is not None
                            and parsed["request_id"] != req_id
                        ):
                            continue
                        result = parsed if isinstance(parsed, dict) else {"raw": text}
                        break
                    if result is not None:
                        break
                    if eof:
                        trailing = buf.strip()
                        if trailing:
                            text = trailing.decode("utf-8", "replace")
                            try:
                                parsed = json.loads(text)
                            except Exception:
                                result = {"raw": text}
                            else:
                                if not _is_ipc_event_message(parsed, expected_ids) and not (
                                    isinstance(parsed, dict)
                                    and "request_id" in parsed
                                    and parsed["request_id"] is not None
                                    and parsed["request_id"] != req_id
                                ):
                                    result = (
                                        parsed if isinstance(parsed, dict) else {"raw": text}
                                    )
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
            last_exc = None
            break
        except (OSError, ConnectionError, TimeoutError, socket.timeout) as exc:
            last_exc = exc
            if attempt + 1 >= max_attempts:
                break
            time.sleep(retry_backoff)
    if last_exc is not None:
        raise HTTPException(status_code=409, detail=f"mpv IPC not available: {last_exc}")

    return result if result is not None else {}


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
    if not ipc_path or not os.path.exists(ipc_path):
        raise HTTPException(
            status_code=409, detail="mpv IPC socket not available (is it playing?)"
        )

    prepared = [_prepare_ipc_payload(p) for p in payloads]
    encoded_batch = b"".join((json.dumps(p) + "\n").encode("utf-8") for p, _ in prepared)
    max_attempts = max(1, int(mpv_ipc_retry_count() if attempts is None else attempts))
    retry_backoff = (
        mpv_ipc_retry_backoff_sec() if backoff is None else max(0.0, float(backoff))
    )
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            deadline = time.monotonic() + max(0.01, float(timeout))
            s.settimeout(max(0.01, deadline - time.monotonic()))
            s.connect(ipc_path)
            s.sendall(encoded_batch)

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
                        req_id_for_idx = prepared[idx][1]
                        queue = pending_by_id.get(req_id_for_idx)
                        if queue:
                            try:
                                queue.remove(idx)
                            except ValueError:
                                pass
                        received += 1
                        return

            def _handle_line(raw_line: bytes) -> None:
                nonlocal received
                line = raw_line.strip()
                if not line:
                    return
                try:
                    parsed = json.loads(line.decode("utf-8", "replace"))
                except Exception:
                    _assign_next_unmatched({"error": "parse_error"})
                    return
                if _is_ipc_event_message(parsed, expected_ids):
                    return
                if (
                    isinstance(parsed, dict)
                    and "request_id" in parsed
                    and parsed["request_id"] is not None
                ):
                    rid = parsed["request_id"]
                    queue = pending_by_id.get(rid)
                    if queue:
                        idx = queue.popleft()
                        results[idx] = parsed
                        received += 1
                    return
                _assign_next_unmatched(
                    parsed if isinstance(parsed, dict) else {"error": "parse_error"}
                )

            buf = b""
            eof = False
            while received < len(prepared):
                while b"\n" in buf and received < len(prepared):
                    raw_line, buf = buf.split(b"\n", 1)
                    _handle_line(raw_line)
                if received >= len(prepared):
                    break
                if eof:
                    if buf.strip():
                        _handle_line(buf)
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

            if received == 0:
                return []
            return [
                r if r is not None else {"error": "missing_response"} for r in results
            ]
        except (OSError, ConnectionError, TimeoutError, socket.timeout) as exc:
            last_exc = exc
            if attempt + 1 >= max_attempts:
                break
            time.sleep(retry_backoff)
        finally:
            try:
                s.close()
            except Exception:
                pass
    if last_exc is not None:
        raise HTTPException(status_code=409, detail=f"mpv IPC not available: {last_exc}")
    return []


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


def get_property(
    prop: str,
    *,
    prefer_host: bool,
    live_ipc_required: bool,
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
    if not prefer_host and not live_ipc_required:
        cached = cache_get(prop, cache_ttl_sec())
        if cached is not None:
            return project_property(key, cached)
    host_val = host_property(prop) if prefer_host else None
    if prefer_host and (not live_ipc_required) and host_val is not None:
        if key:
            cache_update({key: host_val})
        return project_property(key, host_val)
    if prefer_host and (not live_ipc_required) and runtime_supports_property(key):
        cached = cache_get(prop, cache_stale_sec())
        if cached is not None:
            return project_property(key, cached)
    try:
        r = command_fn(["get_property", prop])
    except Exception:
        host_val = host_property(prop)
        if host_val is not None:
            if key:
                cache_update({key: host_val})
            return project_property(key, host_val)
        cached = cache_get(prop, cache_stale_sec())
        if cached is not None:
            return project_property(key, cached)
        return project_property(key, host_property(prop))
    if r.get("error") != "success":
        host_val = host_property(prop)
        if host_val is not None:
            if key:
                cache_update({key: host_val})
            return project_property(key, host_val)
        cached = cache_get(prop, cache_stale_sec())
        if cached is not None:
            return project_property(key, cached)
        return project_property(key, host_property(prop))
    if "data" in r:
        val = r.get("data")
        if key:
            cache_update({key: val})
        return project_property(key, val)
    host_val = host_property(prop)
    if host_val is not None:
        if key:
            cache_update({key: host_val})
        return project_property(key, host_val)
    cached = cache_get(prop, cache_stale_sec())
    if cached is not None:
        return project_property(key, cached)
    return project_property(key, host_property(prop))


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
    fresh_live_ipc = False
    if fresh and prefer_host and not live_ipc_required:
        snap = runtime_snapshot()
        if isinstance(snap, dict) and snap.get("mpv_runtime_initialized") is True:
            detail = str(snap.get("mpv_runtime_sample_detail") or "").strip().lower()
            fresh_live_ipc = detail.startswith("subprocess_runtime") or (
                bool(ipc_path) and os.path.exists(ipc_path)
            )
    host = host_properties(normalized) if prefer_host else {}
    if (
        prefer_host
        and (not live_ipc_required)
        and (not fresh_live_ipc)
        and all(host.get(p) is not None for p in normalized)
    ):
        cache_update(host)
        return project_properties(host)
    if (
        not fresh
        and prefer_host
        and (not live_ipc_required)
        and all(runtime_supports_property(p) for p in normalized)
    ):
        stale = cache_get_many(
            normalized,
            max_age_sec=cache_stale_sec(),
            project_playback=True,
        )
        host_path = host.get("path")
        host_path_text = host_path.strip() if isinstance(host_path, str) else ""
        cached_path = get_cached_path()
        cached_path_text = cached_path.strip() if isinstance(cached_path, str) else ""
        cross_item_host = bool(
            host_path_text and cached_path_text and host_path_text != cached_path_text
        )
        fresh_host = {k: v for k, v in host.items() if v is not None}
        if cross_item_host and fresh_host:
            cache_update(fresh_host)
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
    if not fresh and not prefer_host and (not live_ipc_required):
        cache_ttl = cache_ttl_sec()
        if cache_ttl > 0:
            cached = cache_get_many(normalized, max_age_sec=cache_ttl, project_playback=True)
            if len(cached) == len(normalized):
                return project_properties(cached)
    payloads = [{"command": ["get_property", p]} for p in normalized]
    try:
        resps = ipc_request_many(payloads, timeout=poll_ipc_timeout_sec())
    except Exception:
        fallback_host = host if prefer_host else host_properties(normalized)
        if any(v is not None for v in fallback_host.values()):
            cache_update(fallback_host)
            return project_properties(fallback_host)
        if fresh:
            return {}
        stale = cache_get_many(
            normalized,
            max_age_sec=cache_stale_sec(),
            project_playback=True,
        )
        return project_properties(stale) if stale else {}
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
    if prefer_host:
        for p in normalized:
            if host.get(p) is not None and (not fresh_live_ipc or out.get(p) is None):
                out[p] = host.get(p)
        cache_update(out)
        return project_properties(out)
    host = host_properties(normalized)
    if success_count <= 0:
        if any(v is not None for v in host.values()):
            cache_update(host)
            return project_properties(host)
    else:
        for p in normalized:
            if out.get(p) is None and host.get(p) is not None:
                out[p] = host.get(p)
    cache_update(out)
    return project_properties(out)
