# SPDX-License-Identifier: GPL-3.0-only
"""HDMI-CEC controller subprocess loop, traffic parsers, probe cache, and policy.

Keeps CEC transport, process supervision, and input/standby event parsing
separated from ``player.py`` while delegating playback/mpv control and atomic
session-state persistence back to explicit hooks supplied by the caller.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
import subprocess
import threading
import time
from typing import Any, Callable

from .config import runtime_config
from .debug import get_logger

logger = get_logger("cec_controller")

CEC_TV_ADDR = os.getenv("CEC_TV_ADDR", "0")  # logical address for TV is usually 0

CEC_OPCODE_FEATURE_ABORT = "00"
CEC_OPCODE_STANDBY = "36"
CEC_OPCODE_ROUTING_CHANGE = "80"
CEC_OPCODE_ROUTING_INFORMATION = "81"
CEC_OPCODE_ACTIVE_SOURCE = "82"
CEC_OPCODE_SET_STREAM_PATH = "86"
CEC_OPCODE_REPORT_POWER_STATUS = "90"

# cec-client -d is a log-level bitmask (ERROR=1 WARNING=2 NOTICE=4 TRAFFIC=8). The
# monitor needs TRAFFIC lines (">> ..") to see standby/source events and the
# NOTICE registration line to learn our logical and physical addresses.
CEC_MONITOR_LOG_LEVEL = "15"

_DEFAULT_CONTROLLER_STATUS: dict[str, Any] = {
    "running": False,
    "pid": None,
    "last_error": "",
    "last_command": "",
    "last_command_ok": None,
    "last_command_state": "",
    "last_command_ts": 0.0,
    "last_event": "",
    "last_event_ts": 0.0,
    "restart_count": 0,
    "last_restart_ts": 0.0,
    "phys_addr": "",
    "logical_addr": "",
    "last_tx": "",
    "last_tx_ts": 0.0,
    "last_wake_tx": "",
    "last_wake_tx_ts": 0.0,
    "last_feature_abort": "",
    "last_feature_abort_ts": 0.0,
}

_DEFAULT_AVAILABILITY_STATUS: dict[str, Any] = {
    "available": False,
    "cec_client_available": False,
    "devices": [],
    "adapters_reported": [],
    "permission_ok": False,
    "last_probe_ts": 0.0,
    "last_error": "",
}


def default_controller_status() -> dict[str, Any]:
    return dict(_DEFAULT_CONTROLLER_STATUS)


def default_availability_status() -> dict[str, Any]:
    out = dict(_DEFAULT_AVAILABILITY_STATUS)
    out["devices"] = []
    out["adapters_reported"] = []
    return out


def env_enabled(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def env_any_flag(names: tuple[str, ...]) -> bool | None:
    for name in names:
        raw = runtime_config.snapshot().raw(name)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip().lower() in ("1", "true", "yes", "on")
    return None


def setting_enabled(
    name: str,
    default: bool,
    *,
    get_settings: Callable[[], dict[str, Any]],
) -> bool:
    settings = get_settings()
    if not isinstance(settings, dict):
        return default
    v = str(settings.get(name, "")).strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


def setting_or_env_enabled(
    setting_name: str,
    env_name: str | tuple[str, ...],
    default: bool = False,
    *,
    get_settings: Callable[[], dict[str, Any]],
) -> bool:
    names = (env_name,) if isinstance(env_name, str) else env_name
    env_value = env_any_flag(names)
    if env_value is not None:
        return env_value
    settings = get_settings()
    raw = str(settings.get(setting_name, "")).strip().lower() if isinstance(settings, dict) else ""
    if raw:
        return raw in ("1", "true", "yes", "on")
    return bool(default)


def normalize_phys_value(val: object) -> str | None:
    """Normalize a physical address ("1.0.0.0", "10:00", "1000") to 4 hex chars."""
    raw = str(val or "").strip().lower().replace(".", "").replace(":", "")
    if len(raw) == 4 and all(c in "0123456789abcdef" for c in raw):
        return raw
    return None


def detect_phys_addr_line(line: str) -> str | None:
    """Extract our physical address from cec-client registration output.

    Matches the libcec NOTICE line:
    "CEC client registered: ... , physical address: 1.0.0.0"
    """
    low = (line or "").strip().lower()
    if "physical address" not in low:
        return None
    m = re.search(r"physical address[:=]\s*([0-9a-f](?:[.:][0-9a-f]){3}|[0-9a-f]{4})", low)
    if not m:
        return None
    return normalize_phys_value(m.group(1))


def detect_logical_addr_line(line: str) -> str | None:
    """Use the first registered device, never the base device or unregistered F."""
    match = re.search(
        r"cec client registered:.*?logical address\(es\)\s*=\s*[^,(]*\(([0-9a-e])\)",
        line.lower(),
    )
    return match.group(1) if match else None


def _tv_addr(bindings: CecRuntimeBindings) -> str | None:
    # cec-client's "on" also takes hex. Never interpolate unchecked input into stdin.
    addr = bindings.get_tv_addr().strip().lower().removeprefix("0x")
    return addr if re.fullmatch("[0-9a-f]", addr) else None


def _traffic_frame(line: str) -> tuple[str, str] | None:
    match = re.search(r"(>>|<<)\s*([0-9a-f]{2}(?::[0-9a-f]{2})+)\s*$", line.lower())
    return match.groups() if match else None


def parse_cec_traffic(line: str) -> tuple[str, list[str]] | None:
    frame = _traffic_frame(line)
    if not frame or frame[0] != ">>":
        return None
    _, opcode, *operands = frame[1].split(":")
    return opcode, operands


def normalize_phys_addr(a: str, b: str) -> str:
    """Two CEC operand bytes ("10", "00") -> 4-hex-char physical address ("1000")."""
    return f"{a}{b}"


def cec_device_nodes() -> list[str]:
    out: list[str] = []
    for idx in range(8):
        p = f"/dev/cec{idx}"
        if os.path.exists(p):
            out.append(p)
    return out


def _coerce_pos(pos: object) -> float | None:
    if pos is None:
        return None
    try:
        return float(pos)
    except Exception:
        return None


@dataclass
class CecRuntimeBindings:
    """Dynamic hooks into the host playback adapter (preserves monkeypatch seams)."""

    controller_lock: threading.Lock
    write_lock: threading.Lock
    monitor_stop: threading.Event
    controller_status: dict[str, Any]
    availability_status: dict[str, Any]
    get_proc: Callable[[], subprocess.Popen | None]
    set_proc: Callable[[subprocess.Popen | None], None]
    get_monitor_thread: Callable[[], threading.Thread | None]
    set_monitor_thread: Callable[[threading.Thread | None], None]
    get_last_standby: Callable[[], float]
    set_last_standby: Callable[[float], None]
    get_settings: Callable[[], dict[str, Any]]
    get_tv_addr: Callable[[], str]
    get_monitor_log_level: Callable[[], str]
    run_subprocess: Callable[..., subprocess.CompletedProcess]
    popen_subprocess: Callable[..., subprocess.Popen]
    probe_status: Callable[..., dict[str, Any]]
    start_monitor: Callable[[], None]
    send_cmds: Callable[[str], None]
    is_playing: Callable[[], bool]
    mpv_lock: threading.Lock
    mpv_get: Callable[[str], Any]
    mpv_set: Callable[[str, Any], Any]
    get_pause_reason: Callable[[], str | None]
    on_tv_state: Callable[..., None]
    on_standby_paused: Callable[[float | None, bool], dict[str, Any] | None]
    on_input_away_paused: Callable[[float | None], dict[str, Any] | None]
    on_input_return_resumed: Callable[[], dict[str, Any] | None]
    on_timeline_notify: Callable[[dict[str, Any] | None, str, float | None], None]
    on_standby_event: Callable[[], None]
    on_source_switch_event: Callable[[str, str], None]


def our_phys_addr(bindings: CecRuntimeBindings) -> str | None:
    explicit = normalize_phys_value(os.getenv("RELAYTV_CEC_PHYS_ADDR"))
    if explicit:
        return explicit
    with bindings.controller_lock:
        detected = bindings.controller_status.get("phys_addr")
    return normalize_phys_value(detected)


def cec_enabled(
    bindings: CecRuntimeBindings,
    request_flag: bool | None = None,
) -> bool:
    enabled = setting_or_env_enabled(
        "cec_enabled",
        ("RELAYTV_CEC", "RELAYTV_CEC_ENABLED"),
        False,
        get_settings=bindings.get_settings,
    )
    if enabled:
        return True
    if request_flag and env_enabled("RELAYTV_CEC_ALLOW_REQUEST_OVERRIDE", False):
        return True
    return False


def cec_auto_on_switch(
    bindings: CecRuntimeBindings,
    request_flag: bool | None = None,
) -> bool:
    if request_flag:
        return cec_enabled(bindings, True)
    raw = (os.getenv("RELAYTV_CEC_AUTO_ON_SWITCH") or "").strip()
    if raw:
        return raw.lower() in ("1", "true", "yes", "on") and cec_enabled(bindings, False)
    return cec_enabled(bindings, False)


def cec_monitor_enabled(bindings: CecRuntimeBindings) -> bool:
    raw = (os.getenv("RELAYTV_CEC_MONITOR") or "").strip()
    if raw:
        return raw.lower() in ("1", "true", "yes", "on") and cec_enabled(bindings, False)
    return cec_enabled(bindings, False)


def cec_probe_status(bindings: CecRuntimeBindings, force: bool = False) -> dict[str, Any]:
    now = time.time()
    with bindings.controller_lock:
        cached = dict(bindings.availability_status)
    if (
        not force
        and cached.get("last_probe_ts")
        and (now - float(cached.get("last_probe_ts") or 0.0)) < 10.0
    ):
        return cached

    nodes = cec_device_nodes()
    permission_ok = any(os.access(p, os.R_OK | os.W_OK) for p in nodes)
    status: dict[str, Any] = {
        "available": False,
        "cec_client_available": False,
        "devices": nodes,
        "adapters_reported": [],
        "permission_ok": bool(permission_ok),
        "last_probe_ts": now,
        "last_error": "",
    }
    try:
        p = bindings.run_subprocess(
            ["cec-client", "-l"], text=True, capture_output=True, timeout=3
        )
    except FileNotFoundError:
        status["last_error"] = "cec-client_not_installed"
    except Exception as exc:
        status["last_error"] = str(exc)
    else:
        txt = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
        status["cec_client_available"] = p.returncode == 0
        adapters: list[str] = []
        for ln in txt.splitlines():
            if "adapter:" in ln.lower() or "device:" in ln.lower():
                adapters.append(ln.strip())
        status["adapters_reported"] = adapters[:20]
        if p.returncode != 0:
            status["last_error"] = (
                p.stderr or p.stdout or f"cec-client -l exited {p.returncode}"
            ).strip()[:500]

    status["available"] = bool(
        status["cec_client_available"]
        and (status["adapters_reported"] or nodes)
        and (permission_ok or not nodes)
    )
    with bindings.controller_lock:
        bindings.availability_status.update(status)
    return dict(status)


def update_controller_status(bindings: CecRuntimeBindings, **patch: Any) -> None:
    with bindings.controller_lock:
        bindings.controller_status.update(patch)


def cec_controller_status(bindings: CecRuntimeBindings) -> dict[str, Any]:
    with bindings.controller_lock:
        status = dict(bindings.controller_status)
        proc = bindings.get_proc()
    if proc is not None:
        status["running"] = proc.poll() is None
        status["pid"] = proc.pid
    status["availability"] = bindings.probe_status()
    return status


def controller_running(bindings: CecRuntimeBindings) -> bool:
    with bindings.controller_lock:
        proc = bindings.get_proc()
    return proc is not None and proc.poll() is None and proc.stdin is not None


def wait_for_controller(bindings: CecRuntimeBindings, timeout_sec: float = 2.0) -> bool:
    deadline = time.time() + max(0.0, float(timeout_sec))
    while time.time() < deadline:
        if controller_running(bindings):
            return True
        time.sleep(0.05)
    return controller_running(bindings)


def send_via_controller(
    bindings: CecRuntimeBindings, cmds: str, *, wake_addr: str | None = None
) -> bool:
    with bindings.write_lock:
        # Snapshot the address with its owner after waiting for any earlier write.
        with bindings.controller_lock:
            proc = bindings.get_proc()
            logical = bindings.controller_status.get("logical_addr") or ""
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return False

        # Raw Image View On bypasses libCEC's cached unsupported-opcode check.
        # Other targets need libCEC's device-specific "on" or broadcast wake list.
        if wake_addr == "0" and re.fullmatch("[0-9a-e]", logical):
            cmds = f"tx {logical}{wake_addr}:04\nas\n"
        normalized = cmds if cmds.endswith("\n") else f"{cmds}\n"
        try:
            proc.stdin.write(normalized)
            proc.stdin.flush()
            update_controller_status(
                bindings,
                last_command=cmds.strip(),
                last_command_ok=True,
                last_command_state="sent",
                last_command_ts=time.time(),
            )
            return True
        except Exception as exc:
            update_controller_status(
                bindings,
                last_command=cmds.strip(),
                last_command_ok=False,
                last_command_state="failed",
                last_command_ts=time.time(),
                last_error=str(exc),
            )
            logger.warning("cec_controller_send_failed error=%s", exc)
            return False


def send_one_shot(bindings: CecRuntimeBindings, cmds: str) -> None:
    try:
        p = bindings.run_subprocess(
            ["cec-client", "-s", "-d", "1"],
            input=cmds,
            text=True,
            capture_output=True,
            timeout=6,
        )
        update_controller_status(
            bindings,
            last_command=cmds.strip(),
            last_command_ok=(p.returncode == 0),
            last_command_state=("completed" if p.returncode == 0 else "failed"),
            last_command_ts=time.time(),
        )
        # Some adapters return non-zero even if it worked; be tolerant but log.
        if p.returncode != 0:
            logger.warning("cec_send_nonzero rc=%s", p.returncode)
            if (p.stderr or "").strip():
                logger.warning("cec_send_stderr %s", (p.stderr or "").strip())
            if (p.stdout or "").strip():
                logger.warning("cec_send_stdout %s", (p.stdout or "").strip())
    except FileNotFoundError:
        logger.info("cec_unavailable cec-client_not_installed")
        update_controller_status(
            bindings,
            last_command=cmds.strip(),
            last_command_ok=False,
            last_command_state="failed",
            last_command_ts=time.time(),
            last_error="cec-client_not_installed",
        )
    except Exception as exc:
        logger.warning("cec_send_failed error=%s", exc)
        update_controller_status(
            bindings,
            last_command=cmds.strip(),
            last_command_ok=False,
            last_command_state="failed",
            last_command_ts=time.time(),
            last_error=str(exc),
        )


def cec_send(bindings: CecRuntimeBindings, cmds: str) -> None:
    """Send commands to cec-client stdin. Example cmds: "on 0\\nas\\n"."""
    if cec_monitor_enabled(bindings):
        if not controller_running(bindings):
            bindings.start_monitor()
            wait_for_controller(bindings)
        if send_via_controller(bindings, cmds):
            return
    send_one_shot(bindings, cmds)


def tv_on_and_switch(bindings: CecRuntimeBindings) -> None:
    """Power on the TV (best-effort) and switch to this source."""
    tv = _tv_addr(bindings)
    fallback = f"on {tv or '0'}\nas\n"
    if not cec_monitor_enabled(bindings) or not controller_running(bindings):
        bindings.send_cmds(fallback)
    elif not send_via_controller(bindings, fallback, wake_addr=tv):
        send_one_shot(bindings, fallback)


def pause_for_tv_standby(bindings: CecRuntimeBindings) -> None:
    """Pause mpv and commit session atomically under MPV_LOCK; notify timelines outside."""
    now = time.time()
    if now - bindings.get_last_standby() < 2.0:
        return
    bindings.set_last_standby(now)

    try:
        if not bindings.is_playing():
            return

        now_for_notify: dict[str, Any] | None = None
        pos_f: float | None = None
        cur_paused = False
        committed = False
        with bindings.mpv_lock:
            if not bindings.is_playing():
                return
            try:
                cur_paused = bool(bindings.mpv_get("pause"))
            except Exception:
                cur_paused = False

            pos = None
            try:
                pos = bindings.mpv_get("time-pos")
            except Exception:
                pos = None

            try:
                bindings.mpv_set("pause", True)
            except Exception as exc:
                logger.warning("cec_standby_pause_failed error=%s", exc)
                return

            pos_f = _coerce_pos(pos)
            now_for_notify = bindings.on_standby_paused(pos_f, cur_paused)
            committed = True

        if committed:
            bindings.on_timeline_notify(now_for_notify, "paused", pos_f)
            if not cur_paused:
                logger.info("cec_tv_standby_paused position=%s", pos)
    except Exception as exc:
        logger.warning("cec_standby_handler_error error=%s", exc)


def handle_tv_source_switch(
    bindings: CecRuntimeBindings,
    phys: str,
    *,
    event: str,
    our_phys_fn: Callable[[], str | None] | None = None,
) -> None:
    """Pause/resume playback when the TV's active input moves away from or back to us."""
    bindings.on_tv_state(active_source_phys_addr=phys, last_event=event)
    ours = our_phys_fn() if callable(our_phys_fn) else our_phys_addr(bindings)
    if not ours:
        return
    if phys != ours:
        if (
            setting_enabled(
                "tv_pause_on_input_change", True, get_settings=bindings.get_settings
            )
            and bindings.is_playing()
        ):
            pos_f: float | None = None
            paused_ok = False
            now_for_notify: dict[str, Any] | None = None
            with bindings.mpv_lock:
                if not bindings.is_playing():
                    return
                try:
                    pos = bindings.mpv_get("time-pos")
                except Exception:
                    pos = None
                try:
                    bindings.mpv_set("pause", True)
                    paused_ok = True
                except Exception:
                    paused_ok = False
                if paused_ok:
                    pos_f = _coerce_pos(pos)
                    now_for_notify = bindings.on_input_away_paused(pos_f)
            if paused_ok:
                bindings.on_timeline_notify(now_for_notify, "paused", pos_f)
        return

    if (
        setting_enabled(
            "tv_auto_resume_on_return", False, get_settings=bindings.get_settings
        )
        and bindings.get_pause_reason() in ("input_changed", "tv_standby")
        and bindings.is_playing()
    ):
        resumed_ok = False
        now_for_notify = None
        with bindings.mpv_lock:
            if (
                not bindings.is_playing()
                or bindings.get_pause_reason() not in ("input_changed", "tv_standby")
            ):
                return
            try:
                bindings.mpv_set("pause", False)
                resumed_ok = True
            except Exception:
                resumed_ok = False
            if resumed_ok:
                now_for_notify = bindings.on_input_return_resumed()
        if resumed_ok:
            bindings.on_timeline_notify(now_for_notify, "playing", None)


def _reset_observations_locked(bindings: CecRuntimeBindings) -> None:
    """Forget registration and TV observations together under controller_lock."""
    bindings.controller_status.update(logical_addr="", phys_addr="")
    # update_tv_state ignores None. A new power report must not revive an old input.
    bindings.on_tv_state(tv_power_status="unknown", active_source_phys_addr="")


def _handle_monitor_line(bindings: CecRuntimeBindings, line: str) -> None:
    line = line.strip()
    low = line.lower()
    if low.startswith("error:"):
        update_controller_status(bindings, last_error=line)
        logger.error("cec_client_error %s", line)
        return
    if low.startswith("warning:"):
        logger.warning("cec_client_warning %s", line)
        return
    if "unregistering client:" in low:
        with bindings.controller_lock:
            _reset_observations_locked(bindings)
        return
    if "cec client registered:" in low:
        logical = detect_logical_addr_line(line) or ""
        phys = detect_phys_addr_line(line) or ""
        update_controller_status(bindings, logical_addr=logical, phys_addr=phys)
        logger.info("cec_registered logical_addr=%s phys_addr=%s", logical, phys)
        return

    frame = _traffic_frame(line)
    if frame:
        direction, raw = frame
        header, opcode, *operands = raw.split(":")
        now = time.time()
        if direction == "<<":
            tx = {"last_tx": raw, "last_tx_ts": now}
            if opcode == "04":
                tx.update(last_wake_tx=raw, last_wake_tx_ts=now)
            update_controller_status(bindings, **tx)
            return

        update_controller_status(bindings, last_event=opcode, last_event_ts=now)
        if opcode == CEC_OPCODE_FEATURE_ABORT:
            update_controller_status(bindings, last_feature_abort=raw, last_feature_abort_ts=now)
            logger.warning("cec_feature_abort frame=%s", raw)
            return
        if opcode == CEC_OPCODE_STANDBY:
            # Only a TV broadcast implies TV standby. A direct request asks
            # its recipient to pause, even when sent by another device.
            with bindings.controller_lock:
                ours = bindings.controller_status.get("logical_addr")
            if header == "0f":
                bindings.on_tv_state(tv_power_status="standby", last_event="standby")
                bindings.on_standby_event()
            elif header[1] == ours:
                bindings.on_standby_event()
            return

        if opcode == CEC_OPCODE_ACTIVE_SOURCE and len(operands) >= 2:
            bindings.on_source_switch_event(
                normalize_phys_addr(operands[0], operands[1]),
                "active_source",
            )
            return

        # TVs announce a return to an input with <Set Stream Path>
        # more reliably than a fresh <Active Source> broadcast.
        if opcode == CEC_OPCODE_SET_STREAM_PATH and len(operands) >= 2:
            bindings.on_source_switch_event(
                normalize_phys_addr(operands[0], operands[1]),
                "set_stream_path",
            )
            return

        if opcode in (CEC_OPCODE_ROUTING_CHANGE, CEC_OPCODE_ROUTING_INFORMATION):
            bindings.on_tv_state(last_event="routing_change")
            return

        # CEC_TV_ADDR customizes the wake destination, not the TV's identity.
        if opcode == CEC_OPCODE_REPORT_POWER_STATUS and operands and header[0] == "0":
            status_map = {
                "00": "on",
                "01": "standby",
                "02": "in_transition_standby_to_on",
                "03": "in_transition_on_to_standby",
            }
            bindings.on_tv_state(
                tv_power_status=status_map.get(operands[0], "unknown"),
                last_event="power_status",
            )
            return

    detected_phys = detect_phys_addr_line(line)
    if detected_phys:
        update_controller_status(bindings, phys_addr=detected_phys)
        logger.info("cec_phys_addr_detected phys_addr=%s", detected_phys)
        return

    if "standby" in low and ("broadcast" in low or "received" in low or "traffic" in low):
        update_controller_status(bindings, last_event="standby_text", last_event_ts=time.time())


def _release_controller(
    bindings: CecRuntimeBindings, proc: subprocess.Popen | None, error: str = ""
) -> bool:
    """An old monitor or delayed stop must never clear its replacement's state."""
    with bindings.controller_lock:
        if bindings.get_proc() is not proc:
            return False
        bindings.set_proc(None)
        bindings.controller_status.update(running=False, pid=None)
        if error:
            bindings.controller_status["last_error"] = error
        _reset_observations_locked(bindings)
        return True


def monitor_loop(bindings: CecRuntimeBindings) -> None:
    """Own cec-client for both event monitoring and command writes."""
    cmd = ["cec-client", "-d", bindings.get_monitor_log_level()]
    restart_count = 0
    while not bindings.monitor_stop.is_set():
        logger.info("cec_controller_start cmd=%s", " ".join(cmd))
        proc = None
        error = ""
        try:
            with bindings.popen_subprocess(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            ) as proc:
                with bindings.controller_lock:
                    bindings.set_proc(proc)
                    _reset_observations_locked(bindings)
                    bindings.controller_status.update(running=True, pid=proc.pid, last_error="")
                while not bindings.monitor_stop.is_set():
                    line = proc.stdout.readline() if proc.stdout else ""
                    if not line:
                        break
                    with bindings.controller_lock:
                        if bindings.get_proc() is not proc or bindings.monitor_stop.is_set():
                            break
                    _handle_monitor_line(bindings, line)

                _terminate_cec_proc(proc)
        except FileNotFoundError:
            logger.info("cec_controller_unavailable cec-client_not_installed")
            error = "cec-client_not_installed"
            break
        except Exception as exc:
            logger.warning("cec_controller_crashed error=%s", exc)
            error = str(exc)
        finally:
            released = _release_controller(bindings, proc, error)
        if not released or bindings.monitor_stop.is_set():
            break
        restart_count += 1
        delay = min(30.0, 1.0 + (restart_count * 2.0))
        update_controller_status(
            bindings,
            restart_count=restart_count,
            last_restart_ts=time.time(),
            last_error="controller_exited",
        )
        bindings.monitor_stop.wait(delay)
    logger.info("cec_controller_stopped")


def _terminate_cec_proc(
    proc: Any,
    *,
    term_timeout: float = 1.5,
    kill_timeout: float = 1.0,
) -> None:
    if proc is None:
        return
    poll_fn = getattr(proc, "poll", None)
    wait_fn = getattr(proc, "wait", None)
    kill_fn = getattr(proc, "kill", None)
    try:
        if callable(poll_fn) and poll_fn() is not None:
            return
    except Exception:
        pass
    try:
        proc.terminate()
    except Exception:
        pass
    timed_out = False
    if callable(wait_fn):
        try:
            wait_fn(timeout=term_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        except Exception:
            pass
    still_alive = timed_out
    if not still_alive and callable(poll_fn) and callable(wait_fn):
        try:
            still_alive = poll_fn() is None
        except Exception:
            still_alive = False
    if still_alive and callable(kill_fn):
        try:
            kill_fn()
        except Exception:
            pass
        if callable(wait_fn):
            try:
                wait_fn(timeout=kill_timeout)
            except Exception:
                pass


def stop_cec_monitor(bindings: CecRuntimeBindings) -> None:
    with bindings.controller_lock:
        bindings.monitor_stop.set()
        proc = bindings.get_proc()
        thread = bindings.get_monitor_thread()
    if proc is not None:
        _terminate_cec_proc(proc)
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=2.0)
    _release_controller(bindings, proc)
    with bindings.controller_lock:
        cur_thread = bindings.get_monitor_thread()
        if cur_thread is not None and not cur_thread.is_alive():
            bindings.set_monitor_thread(None)


def start_cec_monitor(
    bindings: CecRuntimeBindings,
    *,
    loop_target: Callable[[], None] | None = None,
    available_fn: Callable[[], bool] | None = None,
) -> None:
    """Start background CEC monitor thread if enabled and available."""
    with bindings.controller_lock:
        thread = bindings.get_monitor_thread()
        if thread and thread.is_alive():
            return
    if not cec_monitor_enabled(bindings):
        return
    is_avail = (
        available_fn()
        if callable(available_fn)
        else bool(bindings.probe_status().get("available"))
    )
    if not is_avail:
        logger.info("cec_monitor_enabled_but_client_unavailable")
        return

    with bindings.controller_lock:
        thread = bindings.get_monitor_thread()
        if thread and thread.is_alive():
            return
        if not cec_monitor_enabled(bindings):
            return
        bindings.monitor_stop.clear()
        target = loop_target if callable(loop_target) else (lambda: monitor_loop(bindings))
        t = threading.Thread(target=target, name="cec-monitor", daemon=True)
        bindings.set_monitor_thread(t)
        t.start()
